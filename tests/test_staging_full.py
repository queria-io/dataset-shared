import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import staging_full as full


class FullBuildTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_disposable_source_replaces_legacy_and_current_ids(self):
        for key in ("fdl:id", "id"):
            root = self.root / key
            root.mkdir()
            (root / "profiles.yml").write_text("database: calendar\nalias: calendar\n")
            (root / "dbt_project.yml").write_text("+database: calendar\n")
            original = {key: "01912345-6789-7890-aaaa-0123456789ab", "name": "calendar"}
            identity = full.prepare(root, original, "sample")
            self.assertNotEqual(identity, original[key])
            self.assertEqual(json.loads((root / "datapackage.json").read_bytes()), {"name": "sample", "id": identity})

    def test_version_must_match_staging_policy(self):
        policy = full.fdl_versions.load()
        policy["staging_versions"]["queria-io/dataset-calendar"] = "0.54.0"
        policy["python_wheels"]["0.54.0"] = "a" * 64
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "queria-io/dataset-calendar"}, clear=True), \
                patch.object(full.fdl_versions, "load", return_value=policy), \
                patch.object(full.subprocess, "check_output", return_value="fdl 0.53.0"):
            with self.assertRaisesRegex(RuntimeError, "requires FDL 0.54.0"):
                full.run(Path("/bin/fdl"), self.root, {"name": "calendar"}, "1")

    def test_build_receives_no_credentials(self):
        with patch.dict(os.environ, {"PATH": "/bin", "HOME": "/tmp", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "test",
                                     "STG_ACCESS_CLIENT_SECRET": "test", "FDL_REMOTE": "https://data.queria.io/",
                                     "AWS_SECRET_ACCESS_KEY": "test"}, clear=True), \
                patch.object(full.subprocess, "run") as run:
            full.build(Path("/bin/fdl"), self.root, self.root / "store", "calendar_full_1")
        self.assertEqual(run.call_args.args[0], ["bash", "scripts/build.sh"])
        for call in run.call_args_list:
            env = call.kwargs["env"]
            self.assertNotIn("test", env.values())
            self.assertEqual(env["FDL_REMOTE"], full.DATA + "calendar_full_1/")
            self.assertEqual(env["FDL_V2_STORE"], str(self.root / "store"))

    def test_delta_includes_all_values_and_duplicates(self):
        def files(name, values):
            path = str(self.root / (name + ".parquet"))
            with duckdb.connect() as db:
                db.execute(f"COPY (SELECT * FROM (VALUES {values}) t(name, v)) TO ? (FORMAT PARQUET)", [path])
            return [path]

        old = files("old", "('ward', 1), ('x', 2), ('x', 2)")
        new = files("new", "('x', 2), ('x', 2)")
        bad = files("bad", "('x', 2), ('x', 3)")
        before = {"terms.data_elements": old, "terms.identifiers": new}
        after = before | {"terms.data_elements": new}
        full.verify(before, after)
        for table in before:
            with self.assertRaisesRegex(RuntimeError, "Wrong delta"):
                full.verify(before, after | {table: bad})
        with self.assertRaisesRegex(RuntimeError, "Wrong tables"):
            full.verify(before, {"terms.data_elements": new})

    def test_readback_before_index_and_skip_unchanged(self):
        store = self.root / "store"
        (store / "commits").mkdir(parents=True)
        for key in ("data", "commits/HEAD", "datapackage.json"):
            (store / key).write_bytes(b"one")
        remote = {}
        with patch.object(full.publish_v2, "client") as client, patch.object(full.publish_v2, "storage") as storage:
            s3 = Mock()
            client.return_value = (s3, "bucket", "")
            s3.put_object.side_effect = lambda **kw: remote.update({kw["Key"]: kw["Body"]})
            storage.return_value = (remote.get,)
            full.transfer({}, store, self.root / "first")
            self.assertEqual(list(remote), ["data", "commits/HEAD", "datapackage.json"])
            remote["data"] = b"corrupt"
            (store / "datapackage.json").write_bytes(b"two")
            with self.assertRaisesRegex(RuntimeError, "R2 object mismatch"):
                full.transfer({}, store, self.root / "second", self.root / "first")
            self.assertEqual(remote["datapackage.json"], b"one")


class InputChangeTest(unittest.TestCase):
    def test_ontology_input_edits_a_row_retained_by_the_sql_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data_elements.csv"
            path.write_text("name,title\nward,W\ncity_code,C\n")
            full.change_input(path, "vocabulary")
            with duckdb.connect() as db:
                query = "select * from read_csv(?) where not (" + full.REMOVE["terms.data_elements"] + ")"
                self.assertEqual(db.execute(query, [str(path)]).fetchall(), [("city_code", "TEST-C")])

class CrossRunTest(unittest.TestCase):
    def test_reject_same_run_and_invalid_cache_id(self):
        for value in ("12", "../foo", "123-2"):
            with patch.dict(os.environ, STG_DBT_CACHE_RUN=value), self.assertRaisesRegex(RuntimeError, "different"):
                full.run(None, None, {"name": "calendar"}, "12")

    def test_restore_verified_metadata_and_require_published_commit(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store, cache = root / "store", root / "cache"
        store.mkdir()
        cache.mkdir()
        name = "calendar_full_123"
        state = hashlib.sha256(name.encode()).hexdigest() + ".json"
        commit = "00000000-0000-0000-0000-000000000001"
        row = {"catalog_etag": commit}
        head = "00000000-0000-0000-0000-000000000000"
        manifest = json.dumps({"name": name, "fdl:commit": commit,
                               "fdl:ducklakeCatalog": {"path": f"commits/{head}.db"}}).encode()
        entry = {"fdl:commit": commit, "fdl:version": "1.0.1", "path": f"commits/{commit}.json",
                 "hash": "sha256:" + hashlib.sha256(manifest).hexdigest()}
        files = {"datapackage.json": json.dumps({"name": name, "resources": [entry]}).encode(),
                 "commits/HEAD": head.encode(), entry["path"]: manifest}
        for func, value in (("api", (200, {"dataset": row})), ("exchange", {"token": "local"}),
                            ("checked_dataset", "1"), ("store_for", {})):
            self.enterContext(patch.object(full, func, return_value=value))
        self.enterContext(patch.object(full.publish_v2, "storage", return_value=(files.__getitem__,)))
        build = self.enterContext(patch.object(full, "build"))
        path = cache / state
        path.write_text('{"commit":"stale"}')
        with self.assertRaisesRegex(RuntimeError, "Cached version"):
            full.verify_cached(None, root, name, cache, store)
        build.assert_not_called()
        path.write_text(json.dumps({"commit": commit}))
        full.verify_cached(None, root, name, cache, store)
        build.assert_called_once_with(None, root, store, name, set())
        self.assertEqual((root / "dbt-state" / state).read_bytes(), path.read_bytes())
        self.assertEqual({str(p.relative_to(store)) for p in store.rglob("*") if p.is_file()}, set(files))
