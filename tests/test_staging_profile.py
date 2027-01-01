"""Check the staging-only comparison without network or credentials."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import staging_inputs as stage
import r2_preflight as profile

VERSION = "01a2a051-c728-7ec3-b730-c3caa1105a74"
AUTH = dict(endpoint="https://" + "a"*32 + ".r2.cloudflarestorage.com",
            store="s3://queria-stg/" + VERSION + "/", access_key_id="test-id",
            secret_access_key="test-secret", session_token="test-token")


class ProfileTest(unittest.TestCase):
    def test_curl_confined_to_metadata_and_stdin(self):
        with patch.object(profile.subprocess, "check_output", return_value=b"body200") as call:
            self.assertEqual(profile.signed_read(AUTH, "commits/HEAD"), b"body")
            args = call.call_args.args[0]
            opts = call.call_args.kwargs
            self.assertEqual(args[-1], AUTH["endpoint"] + "/queria-stg/" + VERSION + "/commits/HEAD")
            self.assertEqual(set(opts["env"]), {"PATH"})
            for secret in ("test-id", "test-secret", "test-token"):
                self.assertNotIn(secret, str(args))
                self.assertIn(secret.encode(), opts["input"])
            call.return_value = b"redirect302"
            with self.assertRaises(ValueError):
                profile.signed_read(AUTH, "datapackage.json")
            with self.assertRaises(ValueError):
                profile.signed_read(AUTH, "../commits/HEAD")
            with self.assertRaises(ValueError):
                profile.signed_read(dict(AUTH, session_token="bad\nvalue"), "commits/HEAD")
            self.assertEqual(call.call_count, 2)

    def test_modes_do_not_change_cache_key(self):
        steps = yaml.safe_load((ROOT / ".github/workflows/sync.yml").read_text())["jobs"]["staging"]["steps"]
        script = next(s["run"] for s in steps if s.get("id") == "comparison")
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "out"
            for selector, mode in [("fast-123", "prefetch"), ("123", "parallel"), ("prefetch-123", "prefetch"),
                                   ("serial-123", "serial"), ("aws-123", "aws"),
                                   ("other-123", None), ("123\nrun=4", None)]:
                out.write_text("")
                r = subprocess.run(["bash", "-eu", "-c", script], env=dict(SELECTOR=selector, GITHUB_OUTPUT=str(out)))
                self.assertEqual(r.returncode == 0, bool(mode))
                self.assertEqual(out.read_text(), f"mode={mode}\nrun=123\n" if mode else "")

    def test_parallel_join_and_mismatch(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(
                os.environ, RUNNER_TEMP=temp, STG_INPUT_CACHE_RUN="123", GITHUB_RUN_ID="124",
                STG_PROFILE="parallel", GITHUB_OUTPUT=temp + "/out"):
            stage.cache_dir().mkdir()
            (stage.cache_dir() / "declared-v1.json").write_text(json.dumps(
                dict(name="imi_inputs_123_1", commit=VERSION)))
            ready = threading.Barrier(3, timeout=5)
            def exchange(kind, **fields):
                ready.wait()
                return {"token": "test"} if kind == "token" else AUTH
            row = {"catalog_etag": VERSION}
            with patch.object(stage.full, "prepare"), patch.object(stage, "commit"), \
                    patch.object(stage, "exchange", side_effect=exchange), \
                    patch.object(stage, "check_inputs", side_effect=lambda *args: ready.wait()), \
                    patch.object(stage, "api", return_value=(200, {"dataset": row})), \
                    patch.object(stage, "checked_dataset", return_value=VERSION), \
                    patch.object(stage, "storage_commit", return_value=None) as storage:
                with self.assertRaisesRegex(RuntimeError, "R2 version"):
                    stage.replay(Path(temp), {"name": "imi"})
                row["catalog_etag"] = None
                with self.assertRaisesRegex(RuntimeError, "Published version"):
                    stage.replay(Path(temp), {"name": "imi"})
                storage.assert_called_once()
                self.assertFalse(Path(temp, "out").exists())
