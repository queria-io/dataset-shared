import json
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import push_main

REF = "refs/heads/main"
TIMEOUT = f"error: PUT {REF}: no answer in 120 s"


class PushMainTest(unittest.TestCase):
    def attempt(self, *, pending=None, head="new", ref=REF, error=TIMEOUT, first=1, retry=0):
        status = {"ref": ref, "remote": "local", "pending": pending, "base": "old" if pending else "new"}
        with (
            patch.object(subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], first, stderr=error),
                subprocess.CompletedProcess([], retry),
            ]) as run,
            patch.object(subprocess, "check_output", return_value=json.dumps(status)) as read,
            patch.object(push_main, "open_store"),
            patch.object(push_main.repo, "head", return_value=SimpleNamespace(id=head) if head else None),
        ):
            result = push_main.push("work", REF)
            for call in run.call_args_list:
                self.assertEqual(call.args[0], ["fdl", "push", "work"])
            return result, run.call_count, read.call_count

    def test_confirmed_merge_and_fast_forward(self):
        self.assertEqual(self.attempt(pending="new"), (0, 2, 1))
        self.assertEqual(self.attempt(), (0, 2, 1))

    def test_wrong_or_missing_head_or_branch(self):
        self.assertEqual(self.attempt(pending="new", head="old"), (1, 1, 1))
        self.assertEqual(self.attempt(head=None), (1, 1, 1))
        self.assertEqual(self.attempt(ref="refs/heads/other"), (1, 1, 1))

    def test_success_and_other_failures_do_not_replay(self):
        self.assertEqual(self.attempt(first=0, error=""), (0, 1, 0))
        self.assertEqual(self.attempt(error=f"PUT {REF}: 422"), (1, 1, 0))
        self.assertEqual(self.attempt(error="PUT versions/data: no answer in 120 s"), (1, 1, 0))

    def answers(self, *errors):
        """The exit code and the number of pushes when the host answers with each error in turn ("" is success)."""
        results = [subprocess.CompletedProcess([], bool(error), stderr=error) for error in errors]
        with patch.object(subprocess, "run", side_effect=results) as run, patch.object(push_main.time, "sleep") as sleep:
            return push_main.push("work", REF), run.call_count, [call.args[0] for call in sleep.call_args_list]

    def test_a_server_error_sends_the_same_push_again(self):
        down = f"error: PUT {REF}: 500 Internal Server Error"
        self.assertEqual(self.answers(down, ""), (0, 2, [60]))
        self.assertEqual(self.answers(down, f"error: PUT {REF}: 503", ""), (0, 3, [60, 120]))
        self.assertEqual(self.answers(down, down, down), (1, 3, [60, 120]))
        self.assertEqual(self.answers(down, f"error: PUT {REF}: 412 has moved"), (1, 2, [60]))

    def test_retry_failure_stays_failed(self):
        self.assertEqual(self.attempt(retry=2), (2, 2, 1))
