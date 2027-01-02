from contextlib import chdir
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import declared_inputs as inputs
import preflight
import pinned_inputs

COMMIT = "00000000-0000-0000-0000-000000000001"
URL = "https://example.org/source.csv"


class DeclaredInputsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.dict(os.environ, FDL_INPUT_STATE="cache", FDL_SOURCE="out",
                                     GITHUB_REPOSITORY="demo/test", FDL_SHA256="wheel",
                                     GITHUB_OUTPUT="output"))
        Path("datapackage.json").write_text('{"name":"demo"}')
        Path("out/.fdl").mkdir(parents=True)
        Path("out/.fdl/HEAD").write_text(COMMIT)
        Path("scripts").mkdir()
        self.spec = dict(version=1, git=True, https=[URL])
        self.declare()
        self.enterContext(patch.object(inputs, "git", side_effect=lambda arg, *a: "tree" if arg == "rev-parse" else ""))
        self.enterContext(patch.object(inputs.dbt, "build_files", return_value=set()))
        for name in ("declared_inputs.py", "install-fdl.sh", "pinned_inputs.py"):
            path = Path("shared/scripts") / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("code")
        def version(name, *_):
            item = {"fdl:version": "1.0.0", "fdl:commit": COMMIT, "path": f"commits/{COMMIT}.json",
                    "hash": "sha256:" + "a" * 64}
            return json.dumps({"name": name, "resources": [item]}).encode()
        self.index = self.enterContext(patch.object(pinned_inputs, "fetch", side_effect=version))
        self.download = self.enterContext(patch.object(inputs, "download", return_value=("a", 1)))
        self.latest = self.enterContext(patch.object(preflight, "remote_commit", return_value=COMMIT))

    def declare(self, **kwargs):
        inputs.CONFIG.write_text(json.dumps(self.spec | kwargs))

    def check(self):
        Path("output").write_text("")
        preflight.main()
        fields = dict(line.split("=", 1) for line in Path("output").read_text().splitlines())
        os.environ.update(FDL_INPUT_KEY=fields["input_key"], FDL_INPUT_EXTERNAL=fields["external"])
        return fields.get("skip") == "true"

    def test_whole_flow(self):
        self.assertFalse(self.check())
        self.latest.assert_not_called()
        inputs.save()
        self.assertTrue(self.check())
        self.latest.return_value = None
        self.assertFalse(self.check())
        self.latest.return_value = COMMIT
        self.download.return_value = ("changed", 1)
        self.assertFalse(self.check())
        self.download.return_value = ("a", 1)
        Path("shared/fetch.py").write_text("change")
        self.assertFalse(self.check())
        self.assertNotIn(URL, inputs.state_path().read_text())

    def test_upstream_release(self):
        self.declare(upstreams=["queria/cao", "queria/e_stat"])
        self.assertIsNone(inputs.dbt.snapshot({}))
        with patch.object(inputs, "upstream_commit", return_value=COMMIT) as head:
            self.assertFalse(self.check())
            inputs.save()
            self.assertTrue(self.check())
            original = self.index.side_effect
            self.index.side_effect = lambda name, *_: original(name).replace(
                COMMIT.encode(), (COMMIT[:-1] + "2").encode()) if name == "e_stat" else original(name)
            head.side_effect = lambda d, _: COMMIT if d == "queria/cao" else COMMIT[:-1] + "2"
            with self.assertRaises(ValueError):
                inputs.save()
            self.assertFalse(self.check())
            head.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                self.check()
            self.assertNotIn("skip=true", Path("output").read_text())

    def test_stale_head_blocks_both_skip_and_normal_build(self):
        self.declare(https=[], upstreams=["queria/cao"])
        with patch.object(inputs, "upstream_commit", return_value=COMMIT[:-1] + "2"):
            for action in (self.check, pinned_inputs.prepare):
                with self.assertRaisesRegex(ValueError, "stale metadata.db"):
                    action()
        self.assertNotIn("skip=true", Path("output").read_text())

    def test_new_release_blocks_legacy_skip_and_build_even_when_head_is_cached(self):
        self.declare(https=[], upstreams=["queria/cao"])
        old = "01912345-6789-7890-aaaa-012345678901"
        new = "01912345-6789-7890-aaaa-012345678902"
        listing = {"name": "cao", "id": COMMIT, "profile": "data-package-catalog",
                   "$schema": "https://fdl.queria.io/schemas/v2/catalog.json", "resources": [
                       {"fdl:version": "1.0.0", "fdl:commit": old, "path": f"commits/{old}.json",
                        "hash": "sha256:" + "a" * 64}]}
        self.index.side_effect = None
        self.index.return_value = json.dumps(listing)
        with patch.object(inputs, "upstream_commit", return_value=old) as head:
            self.assertFalse(self.check())
            inputs.save()
            self.assertTrue(self.check())
            listing["resources"].append({"name": "2.0.0", "fdl:commit": new,
                                         "path": f"datapackage-{new}.json", "hash": "sha256:" + "b" * 64})
            self.index.return_value = json.dumps(listing)
            head.reset_mock()
            for action in (self.check, pinned_inputs.prepare):
                with self.assertRaisesRegex(ValueError, "pinned Iceberg"):
                    action()
            head.assert_not_called()
            self.assertNotIn("skip=true", Path("output").read_text())

    def test_public_head(self):
        self.declare(https=[], upstreams=["queria/cao"])
        header = b"FDL-Version: " + COMMIT.encode() + b"\r\n"
        with patch.object(inputs.subprocess, "check_output") as run:
            for value in (b"", header * 2, b"FDL-Version: latest", header):
                run.return_value = b"HTTP/2 200\r\n" + value + b"\r\n200"
                if value != header:
                    with self.assertRaises(ValueError):
                        inputs.external()
                else:
                    self.assertEqual(inputs.external(), {"queria/cao": COMMIT})
            args = run.call_args.args[0]
            self.assertIn("--head", args)
            self.assertNotIn("--location", args)
            self.assertEqual(args[-1], "https://data.queria.io/datasets/queria/cao/metadata.db")
            self.assertEqual(set(run.call_args.kwargs["env"]), {"PATH"})
            run.return_value = b"HTTP/2 302\r\n" + header + b"\r\n302"
            with self.assertRaises(ValueError):
                inputs.external()

    def test_staging_pin_is_local_and_must_match(self):
        self.declare(https=[], upstreams=["queria/e_stat"])
        url = "https://data.queria.io/datasets/queria/e_stat/metadata.db"
        response = f"HTTP/2 200\r\nFDL-Version: {COMMIT}\r\n\r\n200".encode()
        with patch.object(inputs.subprocess, "check_output", return_value=response) as run:
            with patch.dict(os.environ, FDL_STAGE_E_STAT=COMMIT, FDL_V2_STORE=""):
                inputs.external()
                self.assertEqual(run.call_args.args[0][-1], url)
                os.environ["FDL_V2_STORE"] = "local"
                inputs.external()
                self.assertEqual(run.call_args.args[0][-1], url + "?v=" + COMMIT)
                os.environ["FDL_STAGE_E_STAT"] = COMMIT[:-1] + "2"
                with self.assertRaises(ValueError):
                    inputs.external()

    def test_bad_upstreams(self):
        for bad in ("queria/cao", ["queria/cao"] * 2, [None], ["queria/../a"],
                    ["queria/a?v=abc"], ["other/a"], [f"queria/a{i}" for i in range(17)]):
            self.declare(upstreams=bad)
            with self.assertRaises(ValueError):
                inputs.sources()

    def test_git_only(self):
        self.declare(https=[])
        self.assertFalse(self.check())
        inputs.save()
        self.assertTrue(self.check())
        self.download.assert_not_called()
        with patch.object(inputs, "git", side_effect=lambda a, *args: "new" if a == "rev-parse" else ""):
            self.assertFalse(self.check())

    def test_change_during_build(self):
        self.check()
        self.download.return_value = ("other", 1)
        with self.assertRaises(ValueError):
            inputs.save()
        self.assertFalse(inputs.state_path().exists())

    def test_invalid_configuration(self):
        for extra in ({"git": False}, {"version": True}, {"https": [URL, URL]}, {"https": "url"},
                      {"https": [URL+str(i) for i in range(13)]}, {"unknown": True},
                      {"https": ["http://example.org"]}, {"https": ["https://secret@example.org"]}):
            self.declare(**extra)
            with self.assertRaises(ValueError):
                inputs.sources()
        inputs.CONFIG.write_text('{"git":true,"git":true,"version":1,"https":[]}')
        with self.assertRaises(ValueError):
            inputs.sources()

    def test_remote_failure_never_sets_skip(self):
        self.check()
        inputs.save()
        self.latest.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.check()
        self.assertNotIn("skip=true", Path("output").read_text())

    def test_private_addresses_and_redirects(self):
        with patch.object(inputs.socket, "getaddrinfo", return_value=[(0,0,0,0,("127.0.0.1",443))]):
            with self.assertRaises(ValueError):
                REAL_DOWNLOAD(URL, 100, 1)
        with patch.object(inputs.socket, "getaddrinfo", return_value=[(0,0,0,0,("8.8.8.8",443))]), \
                patch.object(inputs.subprocess, "check_output", return_value=b"302"):
            with self.assertRaises(ValueError):
                REAL_DOWNLOAD(URL, 100, 1)

    def test_workflow_restores_for_declaration_without_dbt_flag(self):
        steps = yaml.safe_load((ROOT / ".github/workflows/sync.yml").read_text())["jobs"]["sync"]["steps"]
        by_name = {s.get("name"): s for s in steps}
        for name in ("Restore dbt input hashes", "Check inputs before setup"):
            self.assertIn("steps.declaration.outputs.enabled == 'true' ||", by_name[name]["if"])
        self.assertIn("FDL_INPUT_KEY", by_name["Build and push"]["env"])
        script = (ROOT / "scripts/build-v2.sh").read_text()
        self.assertGreater(script.index('python3 -S "$here/declared_inputs.py"'), script.index("v2 publish --since"))


REAL_DOWNLOAD = inputs.download
