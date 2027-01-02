"""The staging workflow must never fall back to production."""

import os
import tempfile

import duckdb
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import staging_check as stage
import fdl_versions

ID = "01a2a051-c728-7ec3-b730-c3caa1105a74"
AUTH = dict(store=f"s3://queria-stg/{ID}/", access_key_id="fake", secret_access_key="fake",
            session_token="fake", endpoint="https://" + "1"*32 + ".r2.cloudflarestorage.com")


class StagingTest(unittest.TestCase):
    def test_jobs_are_mutually_exclusive(self):
        spec = yaml.safe_load((ROOT / ".github/workflows/sync.yml").read_text())
        trigger = spec.get("on", spec.get(True))["workflow_call"]
        self.assertIs(trigger["inputs"]["staging_check"]["default"], False)
        self.assertIs(trigger["inputs"]["staging_full"]["default"], False)
        self.assertEqual(spec["jobs"]["sync"]["if"], "${{ !inputs.staging_check && !inputs.staging_full && !inputs.staging_inputs }}")
        job = spec["jobs"]["staging"]
        self.assertEqual(job["if"], "inputs.staging_check")
        self.assertEqual(job["environment"], "staging")
        self.assertNotIn("build-v2.sh", str(job))
        steps = {step.get("id"): step for step in job["steps"]}
        self.assertIn("fdl_versions.py --staging", steps["staging-version"]["run"])
        install = steps["staging-binary"]
        self.assertEqual(install["run"], "bash shared/scripts/install-fdl.sh")
        for key in ("version", "sha256", "artifact"):
            self.assertEqual(install["env"]["FDL_" + key.upper()],
                             "${{ steps.staging-version.outputs." + key + " }}")
        resolved = fdl_versions.resolve(fdl_versions.load(), {}, [], staging=True)
        self.assertEqual((resolved["version"], resolved["artifact"]), ("0.55.0", "wheel"))
        self.assertIn("sha256sum -c -", (ROOT / "scripts/install-fdl.sh").read_text())
        self.assertEqual(next(s for s in job["steps"] if "FDL_BINARY" in s.get("env", {}))["env"]["FDL_BINARY"], "${{ steps.staging-binary.outputs.path }}")
        for repo, (number, _, _) in stage.SOURCES.items():
            self.assertIn(repo + ":" + number, job["steps"][0]["run"])

    def test_sample_targets_are_isolated(self):
        for name in ("calendar", "vocabulary"):
            source = {"name": name, "fdl:id": ID}
            with patch.object(stage, "sample_rows", return_value=[("1", "一"), ("2", "二")]):
                target = stage.staging_source(source)
                self.assertEqual(target["name"], name + "_staging")
                self.assertRegex(target["name"], r"^[a-z][a-z0-9_]{1,62}$")
                self.assertNotIn("fdl:id", target)
                self.assertNotEqual(stage.manifests.dataset_id(target), ID)
                self.assertEqual(target, stage.staging_source(source))
            with patch.object(stage, "sample_rows", return_value=[("1", "一")]):
                with self.assertRaisesRegex(RuntimeError, "Invalid sample"):
                    stage.staging_source(source)
        self.assertEqual(stage.staging_source({"name": "insee"}), {"name": "insee"})

    def test_sample_values_preserve_duplicates(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "source.parquet"
            with duckdb.connect() as db:
                db.execute("COPY (SELECT '01' AS item, '元日' AS label FROM range(2)) TO ? (FORMAT PARQUET)",
                           [str(path)])
            raw = path.read_bytes()
            stage.verify_sample(raw, [("01", "元日")] * 2, root)
            with self.assertRaisesRegex(RuntimeError, "Sample values"):
                stage.verify_sample(raw, [("01", "元日"), ("02", "元日")], root)

    def test_refuses_wrong_ref_event_or_identity(self):
        env = dict(GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main",
                   GITHUB_REPOSITORY="queria-io/ontology", GITHUB_REPOSITORY_ID="1430566541")
        for bad in ({"GITHUB_EVENT_NAME": "push"}, {"GITHUB_REF": "refs/heads/dev"},
                    {"GITHUB_REPOSITORY_ID": "0"}, {"GITHUB_REPOSITORY": "other/ontology"}):
            with patch.dict(os.environ, env | bad, clear=True), self.assertRaises(RuntimeError):
                stage.main()

    def test_access_and_403_fail_closed(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(RuntimeError, "Access"):
            stage.api("/datasets")
        self.assertIsNone(stage.NoRedirect().redirect_request(None, None, 302, "", {}, "https://queria.io"))
        for code in (302, 403):
            with patch.dict(os.environ, STG_ACCESS_CLIENT_ID="id", STG_ACCESS_CLIENT_SECRET="secret"), \
                    patch.object(stage, "build_opener") as opener:
                opener.return_value.open.side_effect = HTTPError("", code, "test", {}, None)
                with self.assertRaisesRegex(RuntimeError, str(code)):
                    stage.api("/datasets", {"name": "insee"}, "key")
                req = opener.return_value.open.call_args.args[0]
                self.assertEqual(req.full_url, "https://stg.queria.io/api/datasets")
                self.assertEqual(req.get_header("Cf-access-client-secret"), "secret")

    def test_requires_service_account_and_github_oidc(self):
        with patch.object(stage.queria_token, "_github_oidc_token") as oidc, patch.object(stage, "api") as api:
            oidc.return_value = None
            with self.assertRaisesRegex(RuntimeError, "OIDC"):
                stage.exchange("token")
            api.assert_not_called()
            oidc.return_value = "signed"
            for result in ({"token": "key"}, {"principal_type": "user"}):
                api.return_value = 201, result
                with self.assertRaisesRegex(RuntimeError, "Service account"):
                    stage.exchange("token")

    def test_rejects_unexpected_storage(self):
        for changed in ({"store": f"s3://queria/{ID}/"}, {"store": "s3://queria-stg/other/"},
                        {"endpoint": "https://example.org"}):
            with self.assertRaises(RuntimeError):
                stage.store_for(AUTH | changed, ID)

    def test_does_not_replace_unrelated_data(self):
        with patch.object(stage.publish_v2, "restore_latest", return_value=({"path": "old"}, {})), \
                self.assertRaisesRegex(RuntimeError, "Not a staging check"):
            stage.release(None, {"name": "insee"}, "1", None, {}, None, None, step=1)

    def test_create_and_repeat(self):
        for _, name, _ in stage.SOURCES.values():
            for existing in (True, False):
                row = dict(id=ID, full_name="queria/" + name, visibility="private", status="active",
                           archived_at=None, public_url=stage.DATA + name, catalog_etag=None)
                def request(path, body=None, token=None, expected=None):
                    if path.endswith("/token"):
                        return 201, {"principal_type": "service_account", "token": "token"}
                    if path.endswith("/r2-credentials"):
                        self.assertEqual(body["dataset"], "queria/" + name)
                        return 201, AUTH
                    self.assertEqual(token, "token")
                    if path == "/datasets":
                        self.assertEqual(body, {"name": name, "owner": "queria", "visibility": "private"})
                        if existing:
                            return 409, {"error": {"code": "dataset_exists"}}
                        return 201, {"dataset": row.copy()}
                    if path.endswith("/publish"):
                        row["catalog_etag"] = body["version_id"]
                        return 200, {}
                    self.assertEqual(path, "/datasets/queria/" + name)
                    return 200, {"dataset": row.copy()}
                with patch.object(stage, "api", side_effect=request), \
                        patch.object(stage.queria_token, "_github_oidc_token", return_value="signed") as oidc, \
                        patch.object(stage.publish_v2, "storage", return_value=(None,)), \
                        patch.object(stage, "release", side_effect=["initial", "updated"]) as release:
                    stage.check(None, {"name": name}, "123-1")
                    self.assertEqual(row["catalog_etag"], "updated")
                    self.assertEqual(release.call_args.args[-1], "initial")
                    self.assertEqual([call.kwargs["step"] for call in release.call_args_list], [1, 2])
                    self.assertEqual([c.args[0] for c in oidc.call_args_list],
                                     [stage.queria_token.AUDIENCE, stage.publish_v2.EXCHANGE] * 2)
