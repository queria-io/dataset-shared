import hashlib
import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import dbt_select as dbt  # noqa: E402


class SelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(tmp))
        self.enterContext(patch.dict(os.environ, FDL_DBT_STATE_DIR="cache", FDL_NATIVE_BUILD="1",
                                     FDL_SOURCE="published", FDL_ALLOW_EMPTY=""))
        for directory in (".fdl", "published/.fdl", "models", "shared/macros"):
            Path(directory).mkdir(parents=True)
        Path("datapackage.json").write_text('{"name":"fixture"}')
        Path("published/.fdl/HEAD").write_text("v1")
        self.inputs = {"raw_a": Path("a.csv"), "raw_b": Path("b.csv")}
        for name, path in self.inputs.items():
            path.write_text("1")
            Path(f"models/{name}.sql").write_text(f"select * from read_csv('{path}')")
        Path("models/mart.sql").write_text("select * from {{ ref('raw_a') }}")
        self.assertIsNone(dbt.selection(self.inputs))
        dbt.save()
        dbt.PARENT.write_text('{"fdl:commit":"v1"}')

    def test_only_changed_roots_and_their_descendants(self):
        self.assertEqual(dbt.selection(self.inputs), [])
        self.inputs["raw_a"].write_text("2")
        self.assertEqual(dbt.selection(self.inputs), ["raw_a+"])
        Path("models/mart.sql").write_text("select 1")
        self.assertEqual(dbt.selection(self.inputs), ["mart+", "raw_a+"])
        # An unsuccessful build has no save and cannot advance the checkpoint.
        self.assertEqual(dbt.selection(self.inputs), ["mart+", "raw_a+"])
        Path("published/.fdl/HEAD").write_text("v2")
        dbt.save()
        self.assertIsNone(dbt.selection(self.inputs))
        dbt.PARENT.write_text('{"fdl:commit":"v2"}')
        self.assertEqual(dbt.selection(self.inputs), [])

    def test_full_if_project_changed(self):
        for name in ("models/extra.sql", "shared/macros/m.sql", "dbt_project.yml", "uv.lock"):
            path = Path(name)
            path.write_text("changed")
            self.assertIsNone(dbt.selection(self.inputs))
            path.unlink()
        Path("models/mart.sql").unlink()
        self.assertIsNone(dbt.selection(self.inputs))

    def test_file_cache_never_skips_external_dependencies(self):
        for key in ("dependencies", "fdl:dependencies"):
            Path("datapackage.json").write_text(json.dumps({"name": "fixture", key: {"demo": "*"}}))
            self.assertIsNone(dbt.selection(self.inputs))
        Path("datapackage.json").write_text('{"name":"fixture"}')
        Path("fdl-lock.json").write_text('{"lockfileVersion":1}')
        self.assertIsNone(dbt.selection(self.inputs))

    def test_unsafe_state_runs_all(self):
        for flag in ({"FDL_DBT_STATE_DIR": ""}, {"FDL_NATIVE_BUILD": ""}, {"FDL_ALLOW_EMPTY": "1"}):
            with patch.dict(os.environ, flag):
                self.assertIsNone(dbt.selection(self.inputs))
        self.assertIsNone(dbt.selection({}))
        self.assertFalse(dbt.PENDING.exists())
        for content in ("{", "null", json.dumps({"commit": "v1"})):
            dbt.cache_file().write_text(content)
            self.assertIsNone(dbt.selection(self.inputs))
        dbt.cache_file().unlink()
        self.assertIsNone(dbt.selection(self.inputs))

    def published(self, commit, catalog):
        store = Path("remote")
        (store / "commits").mkdir(parents=True, exist_ok=True)
        (store / "commits/HEAD").write_text(catalog)
        raw = json.dumps({"name": "fixture", "fdl:commit": commit,
                          "fdl:ducklakeCatalog": {"path": f"commits/{catalog}.db"}}).encode()
        path = f"datapackage-{commit}.json"
        (store / path).write_bytes(raw)
        entry = {"fdl:version": "1.0.0", "fdl:commit": commit, "path": path,
                 "hash": "sha256:" + hashlib.sha256(raw).hexdigest()}
        (store / "datapackage.json").write_text(json.dumps({"name": "fixture", "resources": [entry]}))
        Path("published/.fdl/HEAD").write_text(commit)
        return store

    def test_metadata_only_release_requires_its_own_cache_and_the_original_catalog(self):
        catalog = "00000000-0000-0000-0000-000000000001"
        release = "00000000-0000-0000-0000-000000000003"
        store = self.published(catalog, catalog)
        with patch.dict(os.environ, FDL_V2_STORE=str(store), FDL_MESSAGE="", FDL_ASSETS=""), \
                patch.object(dbt.subprocess, "check_output", return_value=b"datapackage.json"):
            dbt.prepare(self.inputs)
            dbt.save()
            self.published(release, catalog)
            self.assertFalse(dbt.unchanged())
            dbt.save()
            self.assertTrue(dbt.unchanged())
            head = store / "commits/HEAD"
            for invalid in (release, "00000000-0000-0000-0000-000000000002", ""):
                head.write_text(invalid)
                self.assertFalse(dbt.unchanged())
            head.write_text(catalog)
            (store / f"datapackage-{release}.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "checksum"):
                dbt.unchanged()

    def test_early_exit_requires_identical_inputs_release_and_remote_head(self):
        commit = "00000000-0000-0000-0000-000000000001"
        store = self.published(commit, commit)
        Path("README.md").write_text("description")
        with patch.dict(os.environ, FDL_V2_STORE=str(store), FDL_MESSAGE="", FDL_ASSETS=""), \
                patch.object(dbt.subprocess, "check_output", return_value=b"README.md\0"):
            dbt.prepare(self.inputs)
            dbt.save()
            self.assertTrue(dbt.unchanged())
            for flag in ({"FDL_ALLOW_EMPTY": "1"}, {"FDL_MESSAGE": "explicit"}):
                with patch.dict(os.environ, flag):
                    self.assertFalse(dbt.unchanged())
            (store / "commits/HEAD").write_text("v2")
            self.assertFalse(dbt.unchanged())
            (store / "commits/HEAD").write_text(commit)
            for path in (Path("README.md"), self.inputs["raw_a"], Path("models/mart.sql")):
                before = path.read_bytes()
                path.write_text("new")
                dbt.prepare(self.inputs)
                self.assertFalse(dbt.unchanged())
                path.write_bytes(before)
            dbt.prepare(self.inputs)
            dbt.cache_file().write_text("{")
            self.assertFalse(dbt.unchanged())

    def test_only_output_related_shared_scripts_invalidate_release(self):
        scripts = Path("shared/scripts")
        scripts.mkdir()
        with patch.object(dbt.subprocess, "check_output", return_value=b""):
            dbt.prepare(self.inputs)
            old = dbt.PENDING.read_bytes()
            (scripts / "queria_token.py").write_text("auth")
            (scripts / "staging_full.py").write_text("test")
            dbt.prepare(self.inputs)
            self.assertEqual(old, dbt.PENDING.read_bytes())
            (scripts / "build_v2.py").write_text("write")
            dbt.prepare(self.inputs)
            self.assertNotEqual(old, dbt.PENDING.read_bytes())
