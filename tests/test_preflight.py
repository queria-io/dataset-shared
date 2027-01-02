import io
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from contextlib import chdir

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import preflight as probe


class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.dict(os.environ, FDL_DBT_STATE_DIR="."))
        Path("datapackage.json").write_text('{"name":"calendar"}')
        self.cache = probe.dbt.cache_file()
        self.state = {"commit": "published", "preflight": "same", "release": {"file": "hash"},
                      "models": {"models/main/raw/raw_holidays.sql": ["sql", "old"]}}
        self.cache.write_text(json.dumps(self.state))

    def test_live_source_and_publication_must_both_match(self):
        latest = Mock(return_value="published")
        with patch.object(probe, "holidays", return_value="changed"):
            self.assertFalse(probe.matches("calendar", "same", latest))
            latest.assert_not_called()
        with patch.object(probe, "holidays", return_value="old"):
            self.assertTrue(probe.matches("calendar", "same", latest))
            latest.return_value = "newer"
            self.assertFalse(probe.matches("calendar", "same", latest))

    def test_migration_cannot_skip_a_full_rebuild(self):
        for key in ("FDL_MIGRATED_ID", "FDL_MIGRATION_SHA256"):
            with patch.dict(os.environ, {key: "requested"}), patch.object(probe, "fingerprint") as fingerprint:
                probe.main()
                fingerprint.assert_not_called()

    def test_calendar_encoding(self):
        raw = "祝日\r\n".encode("cp932")
        with patch.object(probe, "urlopen", return_value=io.BytesIO(raw)):
            Path("holidays.csv").write_text(raw.decode("cp932"))
            self.assertEqual(probe.holidays(), probe.dbt.digest(Path("holidays.csv")))

    def test_missing_cache_and_changed_tree(self):
        latest = Mock(return_value="published")
        self.assertFalse(probe.matches("vocabulary", "other", latest))
        self.cache.unlink()
        self.assertFalse(probe.matches("vocabulary", "same", latest))
        latest.assert_not_called()

    def test_reviewed_generator_tree_wheel_and_macros(self):
        repo, name = "queria-io/ontology", "vocabulary"
        blob = probe.GENERATORS[repo, name]
        macro = Path("shared/macros/test.sql")
        macro.parent.mkdir(parents=True)
        macro.write_text("old")
        with patch.object(probe.dbt, "build_files", return_value=set()), patch.object(probe, "git") as git:
            def key(tree="root", wheel="wheel", generator=blob):
                git.side_effect = [generator, "", tree]
                return probe.fingerprint(repo, name, wheel)
            before = key()
            self.assertTrue(before)
            self.assertIsNone(key(generator="new"))
            self.assertNotEqual(before, key(tree="updated"))
            self.assertNotEqual(before, key(wheel="updated"))
            macro.write_text("new")
            self.assertNotEqual(before, key())

    def test_remote_reads_only_verified_catalog(self):
        auth = dict(access_key_id="a", secret_access_key="b", session_token="c", region="auto",
                    endpoint="https://example.org", store="s3://bucket/dataset/")
        with patch.dict(os.environ, FDL_V2_STORE=""), \
                patch.object(probe.publish_v2, "credentials", return_value=auth), \
                patch.object(probe.subprocess, "check_output", return_value=b"head") as read, \
                patch.object(probe.dbt, "verified_commit", side_effect=lambda n, get: get("commits/HEAD")):
            self.assertEqual(probe.remote_commit("calendar"), b"head")
            self.assertIn("s3://bucket/dataset/commits/HEAD", read.call_args.args[0])
            self.assertEqual(read.call_args.kwargs["env"]["AWS_SESSION_TOKEN"], "c")

    def test_workflow_gates_all_setup_and_build_steps(self):
        import yaml

        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/sync.yml"
        steps = yaml.safe_load(workflow.read_text())["jobs"]["sync"]["steps"]
        by_name = {s.get("name") or s.get("uses") or s["run"]: s for s in steps}
        check = by_name["Check inputs before setup"]
        self.assertLess(steps.index(by_name["Restore dbt input hashes"]), steps.index(check))
        for guard in ("!inputs.allow_empty", "!inputs.prepare", "!inputs.mode", "!inputs.push_version"):
            self.assertIn(guard, check["if"])
        for name in ("astral-sh/setup-uv@v7", "uv python install 3.13", "Download FDL v2",
                     "Install dependencies", "Build and push"):
            self.assertLess(steps.index(check), steps.index(by_name[name]))
            self.assertIn("steps.preflight.outputs.skip != 'true'", by_name[name]["if"])
