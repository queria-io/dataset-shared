from contextlib import chdir
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pinned_inputs as pins

A = "01a2cadc-3a34-76e7-b44d-2f75cf00f948"
B = "01a2cf8f-d7d3-7494-9d8b-9bb0a203de43"


class PinTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.enterContext(patch.dict(os.environ, FDL_SOURCE=".", FDL_SELECTED_INPUTS=""))
        Path("scripts").mkdir()
        Path("scripts/inputs.json").write_text('{"version":1,"git":true,"https":[]}')
        self.package = {"dependencies": {"e_stat": "queria/e_stat@*"}}
        Path("datapackage.json").write_text(json.dumps(self.package))
        self.manifest = json.dumps({"name": "e_stat", "fdl:id": A, "fdl:commit": B, "fdl:ducklakeCatalog": {
            "dataPath": pins.BASE + "e_stat/tables/",
            "path": f"commits/{A}.db", "hash": pins.digest(b"db"), "bytes": 2}}).encode()
        self.item = {"fdl:version": "1.11.0", "fdl:commit": B, "path": f"commits/{B}.json",
                     "hash": pins.digest(self.manifest)}
        self.index = json.dumps({"name": "e_stat", "resources": [
            self.item, self.item | {"fdl:version": "1.9.0", "fdl:commit": A, "path": f"commits/{A}.json"},
            self.item | {"fdl:version": "2.0.0", "fdl:withdrawn": "cancelled"}]}).encode()
        self.read = self.enterContext(patch.object(pins, "fetch", return_value=self.index))
        self.selected = pins.resolve(1)
        self.assertEqual(self.selected["e_stat"]["version"], "1.11.0")
        self.assertEqual(self.read.call_count, 1)
        self.assertEqual(self.read.call_args.args[1], "datapackage.json")

    def prepare(self):
        pins.prepare()
        self.entry = self.selected["e_stat"] | {"id": A, "url": pins.BASE + "e_stat/"}
        Path("fdl-lock.json").write_text(json.dumps({"dependencies": {"e_stat": self.entry}}))

    def test_public_sql_keeps_the_selected_commit_and_legacy_path(self):
        root = pins.folder()
        for path in (f"commits/{B}.json", f"datapackage-{B}.json"):
            item = self.selected["e_stat"] | {"path": path}
            sql = f"select * from read_json('{root}/e_stat/datapackage.json')"
            self.assertEqual(pins.published_sql(sql, {"e_stat": item}),
                             f"select * from read_json('{pins.BASE}e_stat/{path}')")
        for changed in ({}, {"e_stat": item | {"path": f"commits/{A}.json"}}):
            with self.assertRaises(ValueError):
                pins.published_sql(sql, changed)
        with self.assertRaisesRegex(ValueError, "local input"):
            pins.published_sql(sql.replace("datapackage.json", "metadata.db"), self.selected)

    def test_lock_and_reused_catalog(self):
        self.prepare()
        project = pins.for_build(self.package)
        self.assertEqual(project["fdl:dependencies"]["e_stat"]["version"], "=1.11.0")
        self.read.side_effect = [self.manifest, b"db"]
        pins.materialize()
        self.assertEqual(self.read.call_args.args[1], f"commits/{A}.db")
        self.assertEqual((pins.folder() / "e_stat/datapackage.json").read_bytes(), self.manifest)
        self.assertEqual((pins.folder() / "e_stat/metadata.db").read_bytes(), b"db")
        (pins.folder() / "e_stat/metadata.db").write_bytes(b"xx")
        with self.assertRaisesRegex(ValueError, "materialized catalog mismatch"):
            pins.check_lock(Path("."), materialized=True)

    def test_named_versions_do_not_trust_unpinned_writer_records(self):
        manifest = json.dumps({"name": "e_stat", "fdl:commit": B, "id": A}).encode()
        entry = {"name": "1.11.0", "fdl:commit": B, "path": f"datapackage-{B}.json", "hash": pins.digest(manifest)}
        index = {"name": "e_stat", "id": A, "resources": [entry]}
        self.read.return_value = json.dumps(index).encode()
        self.assertEqual(pins.choose("e_stat", self.read.return_value)["version"], "1.11.0")
        for action in (lambda: pins.resolve(1), pins.prepare):
            with self.assertRaisesRegex(ValueError, "pinned Iceberg"):
                action()
        self.assertFalse(pins.folder().exists())
        index["resources"].append(self.item)
        with self.assertRaisesRegex(ValueError, "mixed"):
            pins.choose("e_stat", json.dumps(index))

    def test_repository_lock_is_never_advanced_or_rewritten(self):
        lock = Path("fdl-lock.json")
        entry = self.selected["e_stat"] | {"id": A, "url": pins.BASE + "e_stat/"}
        for key, value in (("commit", A), ("path", f"commits/{A}.json"), ("version", "1.0.0"),
                           ("catalog", pins.BASE + "e_stat/rest/" + A)):
            original = json.dumps({"lockfileVersion": 1, "dependencies": {"e_stat": entry | {key: value}}})
            lock.write_text(original)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "lock mismatch"):
                pins.prepare()
            self.assertEqual(lock.read_text(), original)
        self.assertFalse(pins.folder().exists())

    def test_pathless_lock_and_legacy_manifest_identity(self):
        self.prepare()
        del self.entry["path"]
        path = Path("fdl-lock.json")
        path.write_text(json.dumps({"lockfileVersion": 2, "dependencies": {"e_stat": self.entry}}))
        self.read.side_effect = [self.manifest, b"db"]
        pins.materialize()
        pins.check_lock(Path("."), materialized=True)
        self.entry["id"] = B
        path.write_text(json.dumps({"lockfileVersion": 2, "dependencies": {"e_stat": self.entry}}))
        with self.assertRaisesRegex(ValueError, "materialized input mismatch"):
            pins.check_lock(Path("."), materialized=True)

    def test_catalog_location_checked_before_download(self):
        self.prepare()
        for change in ({"path": "commits/" + "-" * 36 + ".db"}, {"dataPath": pins.BASE + "other/tables/"},
                       {"bytes": True}):
            manifest = json.loads(self.manifest)
            manifest["fdl:ducklakeCatalog"].update(change)
            self.read.return_value = json.dumps(manifest).encode()
            self.entry["hash"] = pins.digest(self.read.return_value)
            with patch.object(pins, "check_lock", return_value={"e_stat": self.entry}):
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "invalid catalog"):
                    pins.materialize()
            self.assertEqual(self.read.call_args.args[1], self.item["path"])

    def test_race(self):
        os.environ["FDL_SELECTED_INPUTS"] = json.dumps({"e_stat": {"commit": A}})
        with self.assertRaisesRegex(ValueError, "changed since preflight"):
            pins.prepare()

    def test_corrupt(self):
        self.prepare()
        for replies in ([self.manifest + b" "], [self.manifest, b"xx"]):
            self.read.side_effect = replies
            with self.assertRaisesRegex(ValueError, "mismatch"):
                pins.materialize()
        self.assertFalse((pins.folder() / "e_stat/metadata.db").exists())

    def test_wrong_lock(self):
        self.prepare()
        self.entry["commit"] = A
        Path("fdl-lock.json").write_text(json.dumps({"dependencies": {"e_stat": self.entry}}))
        with self.assertRaisesRegex(ValueError, "lock mismatch"):
            pins.materialize()

    def test_missing_or_unsupported(self):
        with self.assertRaises(ValueError):
            pins.choose("e_stat", self.index, "absent")
        Path("datapackage.json").write_text('{"dependencies":{"e_stat":"queria/e_stat@^1"}}')
        with self.assertRaises(ValueError):
            pins.declarations()
