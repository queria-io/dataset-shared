import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import staging_inputs as stage
import staging_check as check


class StagingInputsTest(unittest.TestCase):
    def test_allowlist_is_only_for_input_mode(self):
        job = yaml.safe_load((ROOT / ".github/workflows/sync.yml").read_text())["jobs"]["staging"]
        for repo, (number, name, _) in check.INPUT_ONLY.items():
            self.assertIn(repo + ":" + number, job["steps"][0]["run"])
            self.assertIn(name, stage.TARGET)
            env = dict(GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main",
                       GITHUB_REPOSITORY=repo, GITHUB_REPOSITORY_ID=number)
            with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(RuntimeError, "Manual"):
                check.main()

    def test_unchanged_must_skip_without_body(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(stage.subprocess, "run") as run:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / "scripts/inputs.json").write_text('{"https":["https://example.org/file"]}')
            def result(*args, env, **kwargs):
                self.assertNotIn("STG_ACCESS_CLIENT_SECRET", env)
                Path(env["GITHUB_OUTPUT"]).write_text("input_key=k\nexternal=e\nskip=true\n")
                return run.return_value
            run.side_effect = result
            with patch.dict(os.environ, GITHUB_REPOSITORY="example", FDL_SHA256="sha",
                            STG_ACCESS_CLIENT_SECRET="fixture"):
                run.return_value.stdout = "Input unchanged (HTTP 304, no body)."
                self.assertIsNone(stage.preflight(root, root / "store", "unchanged"))
                with self.assertRaises(RuntimeError):
                    stage.preflight(root, root / "store", "changed")
                for invalid in ("", "HTTP 200", "HTTP 304 HTTP 200"):
                    run.return_value.stdout = invalid
                    with self.assertRaises(RuntimeError):
                        stage.preflight(root, root / "store", "unchanged")

    def test_change_targets_mart_only(self):
        for name, model in (("zipcode", "addresses/mart/mart_postal_codes.sql"),
                            ("imi", "vocabulary/mart/terms.sql")):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / "models" / model
                path.parent.mkdir(parents=True)
                path.write_text("select 1;\n")
                stage.change(root, name)
                self.assertEqual(path.read_text(), "select 1\noffset 1\n")
