"""scripts/superseded.py のテスト。

実行: uv run --no-project --with 'fdl-cli<0.51' python -m unittest discover -s tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import superseded  # noqa: E402

OLD = "a" * 40
NEW = "b" * 40
ENV = {
    "GITHUB_ACTIONS": "true",
    "GITHUB_REF_TYPE": "branch",
    "GITHUB_REPOSITORY": "queria-io/dataset-x",
    "GITHUB_REF": "refs/heads/main",
    "GITHUB_EVENT_NAME": "push",
    "GITHUB_SHA": OLD,
    "GITHUB_WORKFLOW_REF": "queria-io/dataset-x/.github/workflows/sync.yml@refs/heads/main",
}
APPLY = ".github/workflows/sync.yml"


def ask(runs, head=NEW, env=None):
    return superseded.superseded(env or ENV, head=lambda _repo, _ref: head, runs=lambda _repo, _sha: runs)


class SupersededTest(unittest.TestCase):
    def test_newer_run_waiting_or_running_supersedes(self):
        for status in ("queued", "in_progress", "pending", "waiting", "requested"):
            with self.subTest(status=status):
                self.assertEqual(ask([{"path": APPLY, "status": status}]), NEW)

    def test_newer_run_that_succeeded_supersedes(self):
        self.assertEqual(ask([{"path": APPLY, "status": "completed", "conclusion": "success"}]), NEW)

    def test_newer_run_that_failed_or_was_cancelled_does_not(self):
        for conclusion in ("failure", "cancelled", "timed_out"):
            with self.subTest(conclusion=conclusion):
                self.assertIsNone(ask([{"path": APPLY, "status": "completed", "conclusion": conclusion}]))

    def test_newer_commit_without_a_run_of_this_workflow_does_not(self):
        # paths-ignore で Apply を起こさなかった変更 (Worker だけの変更など) では、この run が作る
        self.assertIsNone(ask([]))
        self.assertIsNone(ask([{"path": ".github/workflows/check.yml", "status": "in_progress"}]))

    def test_branch_that_has_not_moved_does_not(self):
        self.assertIsNone(ask([{"path": APPLY, "status": "in_progress"}], head=OLD))

    def test_unreadable_head_does_not(self):
        self.assertIsNone(ask([{"path": APPLY, "status": "in_progress"}], head=None))

    def test_outside_a_branch_run_does_not(self):
        for change in ({"GITHUB_ACTIONS": ""}, {"GITHUB_REF_TYPE": "tag"}, {"GITHUB_SHA": "HEAD"}):
            with self.subTest(change=change):
                self.assertIsNone(ask([{"path": APPLY, "status": "in_progress"}], env={**ENV, **change}))

    def test_scheduled_or_manual_run_does_not(self):
        # 取得元の更新を取り込む run と --allow-empty の手動実行は、後の push の run が代わりにビルドするとは限らない
        for event in ("schedule", "workflow_dispatch"):
            with self.subTest(event=event):
                self.assertIsNone(
                    ask([{"path": APPLY, "status": "in_progress"}], env={**ENV, "GITHUB_EVENT_NAME": event})
                )

    def test_changed_directories_stops_only_for_a_directory_changed_since(self):
        env = {**ENV, "FDL_CHANGED_DIRECTORIES": "1"}
        for changed, expected in ((True, NEW), (False, None)):
            with self.subTest(changed=changed):
                self.assertEqual(
                    superseded.superseded(
                        env,
                        head=lambda _repo, _ref: NEW,
                        runs=lambda _repo, _sha: [{"path": APPLY, "status": "queued"}],
                        changed=lambda _repo, _sha, _newer: changed,
                    ),
                    expected,
                )

    def test_changed_directories_that_cannot_be_compared_does_not(self):
        def fail(_repo, _sha, _newer):
            raise OSError

        self.assertIsNone(
            superseded.superseded(
                {**ENV, "FDL_CHANGED_DIRECTORIES": "1"},
                head=lambda _repo, _ref: NEW,
                runs=lambda _repo, _sha: [{"path": APPLY, "status": "queued"}],
                changed=fail,
            )
        )

    def test_github_that_cannot_be_read_does_not(self):
        def fails(_repo, _sha):
            raise OSError("HTTP Error 404: Not Found")

        self.assertIsNone(superseded.superseded(ENV, head=lambda _repo, _ref: NEW, runs=fails))


if __name__ == "__main__":
    unittest.main()
