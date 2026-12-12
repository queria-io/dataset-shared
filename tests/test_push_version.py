"""push_version.py のテスト。

実行: python -m unittest discover -s tests
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import push_version  # noqa: E402

HEAD = "01900000-0000-7000-8000-000000000001"
NEW = "01900000-0000-7000-8000-000000000002"
OLD = "01900000-0000-7000-8000-000000000000"


def _version(vid, *parents):
    return mock.Mock(id=vid, parents=tuple(parents))


class DecideTest(unittest.TestCase):
    def _decide(self, version, head, bases=()):
        from fdl import repo

        read = (lambda store, vid: version) if version else mock.Mock(side_effect=repo.RepoError("no version"))
        with mock.patch("fdl.repo.read_version", side_effect=read), \
                mock.patch("fdl.repo.head", return_value=head), \
                mock.patch("fdl.repo.merge_bases", return_value=list(bases)):
            return push_version.decide(object(), version.id if version else NEW)

    def test_committed_on_apply(self):
        self.assertEqual(self._decide(_version(NEW, HEAD), _version(HEAD, OLD)), "forward")

    def test_apply_already_there(self):
        self.assertEqual(self._decide(_version(NEW, HEAD), _version(NEW, HEAD)), "current")

    def test_apply_moved_past_it(self):
        version = _version(NEW, HEAD)
        self.assertEqual(self._decide(version, _version("01900000-0000-7000-8000-000000000003", NEW), [version]), "current")

    def test_apply_moved_elsewhere(self):
        with self.assertRaises(ValueError):
            self._decide(_version(NEW, OLD), _version(HEAD, OLD), [_version(OLD)])

    def test_not_uploaded(self):
        with self.assertRaises(ValueError):
            self._decide(None, _version(HEAD, OLD))

    def test_not_an_id(self):
        with self.assertRaises(ValueError):
            push_version.decide(object(), "../refs/heads/main")


if __name__ == "__main__":
    unittest.main()
