"""promote.py のテスト。実行: python -m unittest tests.test_promote"""

import os
import re
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import promote  # noqa: E402


def run(at, conclusion="success", event="schedule"):
    return {"event": event, "conclusion": conclusion, "run_started_at": f"2026-01-0{at}T00:00:00Z"}


class TriedTest(unittest.TestCase):
    def test_earliest_of_the_latest_builds(self):
        runs = {"a": [run(5), run(1)], "b": [run(6, event="push"), run(6, "cancelled"), run(3)]}
        self.assertEqual(promote.tried(runs), ("2026-01-03T00:00:00Z", []))

    def test_failed_or_missing_build_holds_stable_back(self):
        runs = {"a": [run(5)], "b": [run(6, "failure"), run(3)], "c": []}
        self.assertEqual(promote.tried(runs), (None, ["b", "c"]))


class MoveTest(unittest.TestCase):
    def move(self, answers):
        calls = []

        def api(path, method="GET", body=None):
            calls.append((method, body))
            if method != "GET":
                return {}
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(promote, "api", api):
            promote.move("o/r", "new")
        return [call for call in calls if call[0] != "GET"]

    def test_moves_only_forward(self):
        ref = {"object": {"sha": "old"}}
        self.assertEqual(self.move([ref, {"status": "ahead"}]), [("PATCH", {"sha": "new", "force": False})])
        self.assertEqual(self.move([ref, {"status": "behind"}]), [])
        self.assertEqual(self.move([ref, {"status": "identical"}]), [])

    def test_makes_stable_the_first_time(self):
        missing = urllib.error.HTTPError("", 404, "", {}, None)
        self.assertEqual(
            self.move([missing, {"object": {"sha": "head"}}]),
            [("POST", {"ref": "refs/heads/stable", "sha": "head"})],
        )


class WorkflowsTest(unittest.TestCase):
    def test_workflows_name_the_same_canaries(self):
        for name in ("sync.yml", "check.yml"):
            text = (ROOT / ".github/workflows" / name).read_text()
            [names] = re.findall(r"^\s*([\w/|-]+)\) ref=main ;;", text, re.MULTILINE)
            self.assertEqual(names.split("|"), [f"{promote.OWNER}/{canary}" for canary in promote.CANARIES])


if __name__ == "__main__":
    unittest.main()
