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
        for name, model in (("jla", "ndc9/mart/ndc9_relations.sql"),
                            ("zipcode", "addresses/mart/mart_postal_codes.sql"),
                            ("imi", "vocabulary/mart/terms.sql")):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / "models" / model
                path.parent.mkdir(parents=True)
                path.write_text("select 1;\n")
                stage.change(root, name)
                self.assertEqual(path.read_text(), "select 1\noffset 1\n")

    def test_lg_code_keeps_parent_cities(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "models/main/mart/mart_lg_code.sql"
            path.parent.mkdir(parents=True)
            path.write_text("select * from codes;")
            stage.change(root, "lg_code")
            self.assertTrue(path.read_text().endswith("order by (code_type = 'ward') desc, lg_code\noffset 1\n"))
            with self.assertRaises(KeyError):
                stage.change(root, "unknown")

    def test_replay_before_tool_setup(self):
        steps = yaml.safe_load((ROOT / ".github/workflows/sync.yml").read_text())["jobs"]["staging"]["steps"]
        restore = next(s for s in steps if s.get("id") == "input-cache")
        replay = next(s for s in steps if s.get("id") == "replay")
        self.assertTrue(restore["with"]["fail-on-cache-miss"])
        self.assertIn("cache-hit", replay["run"])
        self.assertIn("python3 -S", replay["run"])
        for step in steps:
            if ("setup-uv" in step.get("uses", "") or step.get("id") == "staging-binary"
                    or "FDL_BINARY" in step.get("env", {})):
                self.assertLess(steps.index(replay), steps.index(step))
                self.assertIn("steps.replay.outputs.skip != 'true'", step["if"])

    def test_no_same_run_or_cross_dataset(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ, RUNNER_TEMP=tmp, STG_INPUT_CACHE_RUN="123", GITHUB_RUN_ID="123"):
            with self.assertRaisesRegex(RuntimeError, "different staging run"):
                stage.replay(Path(tmp), {"name": "calendar"})
            os.environ["GITHUB_RUN_ID"] = "124"
            stage.cache_dir().mkdir()
            (stage.cache_dir() / "declared-v1.json").write_text('{"name":"imi_inputs_123_1"}')
            with self.assertRaisesRegex(RuntimeError, "does not belong"):
                stage.replay(Path(tmp), {"name": "calendar"})

    def test_seed_only_persists_input_state(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, RUNNER_TEMP=tmp):
            state = Path(tmp) / "inputs"
            state.mkdir()
            (state / "declared-v1.json").write_text('{"name":"imi_inputs_123_1","commit":"abc"}')
            with self.assertRaisesRegex(RuntimeError, "Wrong cached publication"):
                stage.seed(state, "imi_inputs_123_1", "wrong")
            (state / "body").write_text("not cacheable")
            with self.assertRaisesRegex(RuntimeError, "Unexpected input state"):
                stage.seed(state, "imi_inputs_123_1", "abc")
            self.assertFalse((stage.cache_dir() / "body").exists())

    def test_cross_checkout_without_installed_packages(self):
        import json
        import shutil
        import subprocess
        from contextlib import chdir
        import declared_inputs

        version = "01a2a051-c728-7ec3-b730-c3caa1105a74"
        source = {"name": "imi", "fdl:id": version}
        name = "imi_inputs_123_1"
        with tempfile.TemporaryDirectory() as temp, patch.dict(
                os.environ, RUNNER_TEMP=temp, STG_INPUT_CACHE_RUN="123", GITHUB_RUN_ID="124",
                GITHUB_REPOSITORY="queria-io/dataset-imi", FDL_SHA256="abc",
                GITHUB_OUTPUT=str(Path(temp) / "outputs")):
            base = Path(temp)
            root = base / "one"
            (root / "scripts").mkdir(parents=True)
            (root / "scripts/inputs.json").write_text('{"version":1,"git":true,"https":[]}')
            (root / "datapackage.json").write_text(json.dumps(source))
            (root / "profiles.yml").write_text("database: imi\nalias: imi\n")
            (root / "dbt_project.yml").write_text("+database: imi\n")
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            stage.commit(root)
            other = base / "two"
            shutil.copytree(root, other)
            stage.full.prepare(root, source, name)
            stage.commit(root)
            with chdir(root):
                fingerprint = declared_inputs.fingerprint(os.environ["GITHUB_REPOSITORY"], name, "abc", declared_inputs.external_digest())
            state = base / "inputs"
            state.mkdir()
            (state / "declared-v1.json").write_text(json.dumps(
                dict(name=name, commit=version, fingerprint=fingerprint)))
            stage.seed(state, name, version)
            with patch.object(stage, "exchange", return_value={"token": "fake"}), \
                    patch.object(stage, "api", return_value=(200, {"dataset": {"catalog_etag": version}})), \
                    patch.object(stage, "checked_dataset", return_value="id"), \
                    patch.object(stage, "store_for"), patch.object(stage, "storage_commit", return_value=version), \
                    patch.object(stage.full, "build") as build:
                stage.replay(other, source)
                build.assert_not_called()
            self.assertEqual((base / "outputs").read_text(), "skip=true\n")
