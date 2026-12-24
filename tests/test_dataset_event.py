"""Apply observations use a separate audience and cannot turn a failed build green."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import dataset_event as events  # noqa: E402


def env(repo="municipalities", workflow="sync"):
    return {
        "GITHUB_WORKFLOW_REF": f"queria-io/dataset-{repo}/.github/workflows/{workflow}.yml@refs/heads/main",
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_REF": "refs/heads/main",
        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.org/token?existing=1",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "test-action",
    }


class EventTest(unittest.TestCase):
    def send(self, variables, *args):
        requests = []

        def receive(request, timeout):
            self.assertEqual(timeout, 2)
            requests.append(request)
            return io.BytesIO(b'{"value":"test-jwt"}')

        with patch.dict(os.environ, variables, clear=True), patch(
            "urllib.request.OpenerDirector.open", side_effect=receive
        ):
            events.report(*args)
        oidc, *reports = requests
        self.assertEqual(parse_qs(urlsplit(oidc.full_url).query),
                         {"audience": [events.ENDPOINT], "existing": ["1"]})
        self.assertEqual(oidc.get_header("Authorization"), "Bearer test-action")
        for report in reports:
            self.assertEqual(report.full_url, events.ENDPOINT)
            self.assertEqual(report.get_header("Authorization"), "Bearer test-jwt")
        return [json.loads(report.data) for report in reports]

    def test_plan(self):
        paths = [f"cities/city_{i}" for i in range(101)]
        self.assertEqual(self.send(env(), "planned", " ".join(paths)), [
            {"scope": "apply", "state": "planned", "paths": paths[:100]},
            {"scope": "apply", "state": "planned", "paths": paths[100:]},
        ])

    def test_apply(self):
        for repo, workflow, scope in [
            ("e-stat", "sync", "apply"),
            ("houjin-bangou", "sync-daily", "diff"),
            ("houjin-bangou", "sync", "full"),
        ]:
            self.assertEqual(self.send(env(repo, workflow), "started", "."),
                             [{"scope": scope, "state": "started", "path": "."}])

    def test_daily_bootstrap(self):
        variables = env("houjin-bangou", "sync-daily")
        self.assertEqual(self.send(variables, "fetched", ".", "2026-11-01", "2026-11-30", "full"),
                         [{"scope": "full", "state": "fetched", "path": ".",
                           "from": "2026-11-01", "through": "2026-11-30"}])

    def test_source_checks(self):
        for state in ["checked", "partial"]:
            self.assertEqual(self.send(env(), state, "cities/town"),
                             [{"scope": "apply", "state": state, "path": "cities/town"}])

    def test_no_other_callers(self):
        for variables in [env("other"), env("e-stat", "check-updates"),
                          dict(env(), GITHUB_EVENT_NAME="pull_request"),
                          dict(env(), GITHUB_REF="refs/heads/topic")]:
            self.assertIsNone(events.scope_for(variables))

    def test_build_failure_with_unavailable_reporting(self):
        # Empty directory: build-fdl.sh must fail before touching a remote.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "cities" / "town"
            target.mkdir(parents=True)
            stub = root / "timeout"
            stub.write_text('#!/bin/sh\necho "$4 $5" >> events\nexit 124\n')
            stub.chmod(0o755)
            result = subprocess.run(
                ["bash", ROOT / "scripts" / "build-fdl.sh"], cwd=target, capture_output=True,
                env={"PATH": f"{root}:/usr/bin:/bin", "GITHUB_WORKSPACE": str(root), "FDL_OBSERVE": "1"},
            )
            self.assertEqual(result.returncode, 2)
            self.assertEqual((target / "events").read_text().splitlines(),
                             ["started cities/town", "failed cities/town"])

    def _create_main(self, failures):
        """Finish a push with main missing; fdl branch fails the first ``failures`` times."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "tabledoc.yml").write_text("name: sample\n")
            stubs = {
                "sleep": 'echo "$1" >> sleeps',
                "uv": f"""
case "$3" in
    */push_version.py) echo current ;;
    */sync_branch.py) if [ "$4" = --default-branch ]; then echo refs/heads/main; else echo new; fi ;;
    branch)
        echo "$5 $6" >> branches
        [ "$(wc -l < branches)" -gt {failures} ] || {{ echo "error: PUT refs/heads/main: 500" >&2; exit 1; }}
        ;;
esac
exit 0
""",
            }
            for name, body in stubs.items():
                (root / name).write_text("#!/bin/bash\n" + body)
                (root / name).chmod(0o755)
            result = subprocess.run(
                ["bash", ROOT / "scripts" / "build-fdl.sh"], cwd=root, capture_output=True, text=True,
                env={"PATH": f"{root}:/usr/bin:/bin", "GITHUB_EVENT_NAME": "workflow_dispatch",
                     "FDL_AUTHOR": "test", "FDL_PUSH_VERSION": "stored", "FDL_REMOTE": str(root / "local-only")},
            )
            sleeps = root / "sleeps"
            return (result, (root / "branches").read_text().splitlines(),
                    sleeps.read_text().split() if sleeps.exists() else [])

    def test_creating_main_is_tried_again(self):
        result, branches, sleeps = self._create_main(failures=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(branches, ["main refs/heads/apply"] * 2)
        self.assertEqual(sleeps, ["60"])

    def test_creating_main_gives_up(self):
        result, branches, sleeps = self._create_main(failures=9)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(branches), 3)
        self.assertEqual(sleeps, ["60", "120"])
        self.assertIn("::error::refs/heads/main was not created", result.stderr)

    def test_real_entrypoint_with_stubbed_build_and_reporting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "tabledoc.yml").write_text("name: sample\n")
            # No actual uv, remote, or credentials. The stub returns just the
            # decisions needed to finish the local shell control flow.
            stubs = {
                "timeout": 'echo "$4 $5" >> events',
                "python3": "exit 0",
                "uv": """
case "$3" in
    */built_from.py) if [ "$4" = check ]; then printf '%040d' 1; fi ;;
    */push_version.py) echo current ;;
    */sync_branch.py) echo new ;;
esac
exit 0
""",
            }
            for name, body in stubs.items():
                script = root / name
                script.write_text("#!/bin/sh\n" + body + "\n")
                script.chmod(0o755)
            for event, version, expected in [
                ("schedule", "", "built"),
                ("push", "", "skipped"),
                ("workflow_dispatch", "previous", "skipped"),
            ]:
                with self.subTest(event=event):
                    (root / "events").write_text("")
                    result = subprocess.run(
                        ["bash", ROOT / "scripts" / "build-fdl.sh"], cwd=root,
                        capture_output=True, text=True,
                        env={"PATH": f"{root}:/usr/bin:/bin", "GITHUB_WORKSPACE": str(root),
                             "GITHUB_EVENT_NAME": event, "FDL_OBSERVE": "1",
                             "FDL_AUTHOR": "test", "FDL_PUSH_VERSION": version,
                             "FDL_REMOTE": str(root / "local-only")},
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual((root / "events").read_text().splitlines(),
                                     ["started .", expected + " ."])
