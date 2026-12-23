"""The places pilot must fail closed without changing a v1 publication."""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import publish_places_v2 as pilot

PARENT = "01912345-6789-7890-aaaa-0123456789ab"
AUTH = dict(
    access_key_id="test-id",
    secret_access_key="test-secret",
    session_token="test-token",
    region="auto",
    endpoint="https://example.invalid",
    store="s3://test/prefix/",
)


class PlacesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "datapackage.json").write_text('{"name":"places"}')
        self.raw = json.dumps({"fdl:id": pilot.DATASET_ID, "fdl:commit": PARENT}).encode()
        self.entry = {
            "path": f"commits/{PARENT}.json",
            "fdl:commit": PARENT,
            "fdl:default": True,
            "hash": "sha256:" + hashlib.sha256(self.raw).hexdigest(),
        }

    def read(self, key):
        if key == "datapackage.json":
            return json.dumps({"name": "places", "resources": [self.entry]}).encode()
        self.assertEqual(key, self.entry["path"])
        return self.raw

    def test_workflow_only_after_places_main_promotion(self):
        steps = yaml.safe_load((ROOT / ".github/workflows/sync.yml").read_text())["jobs"]["sync"]["steps"]
        build = next(i for i, step in enumerate(steps) if step.get("id") == "build")
        checkout, publish = steps[build + 1 : build + 3]
        self.assertEqual(checkout["if"], publish["if"])
        for guard in (
            "github.repository == 'queria-io/places'",
            "github.ref == 'refs/heads/main'",
            "inputs.dataset_name == 'places'",
            "vars.PLACES_FDL_V2 == 'true'",
            "steps.build.outputs.main_version != ''",
        ):
            self.assertIn(guard, publish["if"])
        self.assertRegex(checkout["with"]["ref"], "^[a-f0-9]{40}$")
        self.assertNotIn("secrets.", str(publish))

    def test_oidc_has_its_own_audience_and_masks_credentials(self):
        with (
            patch.object(pilot.queria_token, "_github_oidc_token", return_value="jwt") as oidc,
            patch.object(pilot.queria_token, "_post", return_value=AUTH) as post,
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(pilot.credentials(), AUTH)
        oidc.assert_called_once_with("https://queria.io/api/oidc/github/r2-credentials")
        post.assert_called_once_with(pilot.EXCHANGE, {"token": "jwt", "dataset": "queria/places"})
        self.assertEqual(
            output.getvalue().splitlines(),
            ["::add-mask::test-id", "::add-mask::test-secret", "::add-mask::test-token"],
        )

    def test_no_fallback_to_v1_token(self):
        with patch.dict(os.environ, {"FDL_TOKEN": "old"}, clear=True), self.assertRaises(RuntimeError):
            pilot.credentials()

    def test_invalid_parent_never_initializes_a_new_history(self):
        for change in (
            {"hash": "sha256:bad"},
            {"fdl:withdrawn": True},
            {"fdl:default": False},
            {"path": "../other"},
        ):
            with patch.dict(self.entry, change), self.assertRaises(ValueError):
                pilot.restore_parent(self.root, self.read)
        self.raw = json.dumps({"fdl:id": "other", "fdl:commit": PARENT}).encode()
        self.entry["hash"] = "sha256:" + hashlib.sha256(self.raw).hexdigest()
        with self.assertRaises(ValueError):
            pilot.restore_parent(self.root, self.read)
        self.assertFalse((self.root / ".fdl").exists())

    def test_restores_exact_parent_and_limits_credentials_to_storage_commands(self):
        with (
            patch.object(pilot.subprocess, "run") as run,
            patch.object(pilot, "current_v1") as check,
            patch.dict(os.environ, {"ACTIONS_ID_TOKEN_REQUEST_TOKEN": "bearer", "AWS_SESSION_TOKEN": "old"}),
        ):
            pilot.publish(self.root, "fdl", "version", AUTH, self.read)
        check.assert_called_once_with("version")
        self.assertEqual((self.root / ".fdl/HEAD").read_text().strip(), PARENT)
        self.assertEqual((self.root / ".fdl/commits" / PARENT / "datapackage.json").read_bytes(), self.raw)
        calls = run.call_args_list
        self.assertEqual([c.args[0][1] for c in calls], ["commit", "push", "publish"])
        for c in calls:
            self.assertNotIn("ACTIONS_ID_TOKEN_REQUEST_TOKEN", c.kwargs["env"])
            self.assertTrue(c.kwargs["check"])
        self.assertNotIn("AWS_SESSION_TOKEN", calls[0].kwargs["env"])
        for c in calls[1:]:
            self.assertEqual(c.kwargs["env"]["AWS_SESSION_TOKEN"], "test-token")
        self.assertNotIn("test-secret", (self.root / "datapackage.json").read_text())

    def test_concurrent_change_stops_before_publish(self):
        def move(_version):
            self.entry["fdl:version"] = "2.0.0"

        with (
            patch.object(pilot.subprocess, "run") as run,
            patch.object(pilot, "current_v1", side_effect=move),
        ):
            with self.assertRaisesRegex(RuntimeError, "changed during push"):
                pilot.publish(self.root, "fdl", "version", AUTH, self.read)
            self.assertEqual(run.call_count, 2)
