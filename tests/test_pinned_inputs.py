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
        self.manifest = json.dumps({"name": "e_stat", "fdl:commit": B, "fdl:ducklakeCatalog": {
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
        self.entry = self.selected["e_stat"] | {"url": pins.BASE + "e_stat/"}
        Path("fdl-lock.json").write_text(json.dumps({"dependencies": {"e_stat": self.entry}}))

    def test_lock_and_reused_catalog(self):
        self.prepare()
        project = pins.for_build(self.package)
        self.assertEqual(project["fdl:dependencies"]["e_stat"]["version"], "=1.11.0")
        self.read.side_effect = [self.manifest, b"db"]
        pins.materialize()
        self.assertEqual(self.read.call_args.args[1], f"commits/{A}.db")
        self.assertEqual((pins.folder() / "e_stat/datapackage.json").read_bytes(), self.manifest)
        self.assertEqual((pins.folder() / "e_stat/metadata.db").read_bytes(), b"db")

    def test_named_versions_do_not_trust_unpinned_writer_records(self):
        manifest = json.dumps({"name": "e_stat", "fdl:commit": B, "id": A}).encode()
        entry = {"name": "1.11.0", "fdl:commit": B, "path": f"datapackage-{B}.json", "hash": pins.digest(manifest)}
        index = {"name": "e_stat", "id": A, "resources": [entry]}
        self.read.return_value = json.dumps(index).encode()
        self.selected = pins.resolve(1)
        self.assertEqual(self.selected["e_stat"]["version"], "1.11.0")
        self.prepare()
        self.read.reset_mock()
        self.read.return_value = manifest
        with self.assertRaisesRegex(ValueError, "pinned Iceberg"):
            pins.materialize()
        self.assertEqual(self.read.call_count, 1)
        self.assertEqual(self.read.call_args.args[1], entry["path"])
        index["resources"].append(self.item)
        with self.assertRaisesRegex(ValueError, "mixed"):
            pins.choose("e_stat", json.dumps(index))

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
