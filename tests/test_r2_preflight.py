"""Read the three objects concurrently, but never accept cache data as publication evidence."""
from contextlib import chdir
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import r2_preflight as probe

VERSION = "01a2a051-c728-7ec3-b730-c3caa1105a74"
OTHER = "01a2a051-c728-7ec3-b730-c3caa1105a75"
INDEX, HEAD = "datapackage.json", "commits/HEAD"


def objects(legacy=False, catalog=VERSION):
    key = probe.manifests.paths(VERSION)[int(legacy)]
    manifest = json.dumps({"name": "test", "fdl:commit": VERSION,
                           "fdl:ducklakeCatalog": {"path": f"commits/{catalog}.db"}}).encode()
    entry = {"fdl:commit": VERSION, "fdl:version": "1.0.0", "path": key,
             "hash": "sha256:" + hashlib.sha256(manifest).hexdigest()}
    return {key: manifest, HEAD: catalog.encode(),
            INDEX: json.dumps({"name": "test", "resources": [entry]}).encode()}


class R2Test(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.layout = Path("layout")

    def test_both_layouts_and_metadata_only(self):
        for legacy in (False, True):
            data = objects(legacy, OTHER)
            self.layout.unlink(missing_ok=True)
            calls = []
            def read(key):
                calls.append(key)
                return data[key]
            self.assertEqual(probe.parallel_commit("test", read, VERSION, self.layout), VERSION)
            expected = list(data)
            if legacy:
                expected.append(probe.manifests.paths(VERSION)[0])
            self.assertCountEqual(calls, expected)
            if not legacy:
                self.layout.unlink()  # Even the first replay must issue all three requests together.
            barrier = threading.Barrier(3, timeout=3)
            def concurrent(key):
                barrier.wait()
                return data[key]
            self.assertEqual(probe.parallel_commit("test", concurrent, VERSION, self.layout), VERSION)

    def test_wrong_path_hint_cannot_choose_manifest(self):
        self.layout.write_bytes(b"legacy")
        data = objects()
        self.assertEqual(probe.parallel_commit("test", data.__getitem__, VERSION, self.layout), VERSION)
        self.assertEqual(self.layout.read_bytes(), b"current")
        self.assertRaises(ValueError, probe.parallel_commit, "test", data.__getitem__, OTHER, self.layout)

    def test_rejects_bad_or_missing_metadata(self):
        data = objects()
        manifest = probe.manifests.paths(VERSION)[0]
        for key, value in [(HEAD, OTHER.encode()), (HEAD, b"invalid"), (INDEX, None),
                           (manifest, data[manifest] + b" "), (manifest, None)]:
            bad = data | {key: value}
            for read in (lambda: probe.dbt_select.verified_commit("test", bad.get),
                         lambda: probe.parallel_commit("test", bad.get, VERSION)):
                try:
                    self.assertIsNone(read())
                except ValueError:
                    pass
        for flag in ("fdl:expired", "fdl:withdrawn"):
            index = json.loads(data[INDEX])
            index["resources"][0][flag] = True
            bad = data | {INDEX: json.dumps(index).encode()}
            self.assertRaises(ValueError, probe.parallel_commit, "test", bad.get, VERSION)

    def test_production_overlap_and_no_skip_on_failure(self):
        self.enterContext(patch.dict(os.environ, FDL_INPUT_STATE="cache", GITHUB_OUTPUT="out",
                                     FDL_V2_STORE="", GITHUB_REPOSITORY="demo/test", FDL_SHA256="abc"))
        Path("scripts").mkdir()
        Path("scripts/inputs.json").write_text("{}")
        Path("datapackage.json").write_text('{"name":"test"}')
        Path("cache").mkdir()
        state = probe.declared_inputs.state_path()
        self.enterContext(patch.object(probe.declared_inputs, "fingerprint", return_value="fingerprint"))
        inputs = self.enterContext(patch.object(probe.declared_inputs, "external_digest", return_value="digest"))
        remote = self.enterContext(patch.object(probe, "production_commit"))
        probe.main()
        remote.assert_not_called()
        self.assertIn("input_key=fingerprint", Path("out").read_text())
        state.write_text(json.dumps(dict(commit=VERSION, name="test", fingerprint="fingerprint")))
        barrier = threading.Barrier(2, timeout=3)
        inputs.side_effect = lambda selected: (barrier.wait(), "digest")[1]
        remote.side_effect = lambda *args: (barrier.wait(), VERSION)[1]
        probe.main()
        self.assertIn("skip=true", Path("out").read_text())
        Path("out").write_text("")
        inputs.side_effect = None
        remote.side_effect = TimeoutError
        self.assertRaises(TimeoutError, probe.main)
        self.assertNotIn("skip=true", Path("out").read_text())

    def test_wrong_origin_and_prefix_rejected_before_fetch(self):
        good = {"endpoint": "https://" + "a"*32 + ".r2.cloudflarestorage.com",
                "store": "s3://queria/dataset/"}
        for override in (dict(endpoint="https://example.org"), dict(store="s3://queria/../"),
                         dict(store="s3://another/dataset/")):
            with self.assertRaises(ValueError):
                probe.signed_read(good | override, INDEX)
