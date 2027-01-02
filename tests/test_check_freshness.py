"""check_freshness.py のテスト。

実行: python -m unittest discover -s tests
"""

import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_freshness  # noqa: E402


class LimitsTest(unittest.TestCase):
    def test_comments_and_blank_lines_are_skipped(self):
        self.assertEqual(check_freshness.limits("# daily\nkkj 3\n\npoi 10 # weekly\n"), {"kkj": 3, "poi": 10})

    def test_the_list_in_the_repository_is_read(self):
        text = (Path(__file__).resolve().parents[1] / "freshness.txt").read_text()
        self.assertEqual(check_freshness.limits(text)["e_stat"], 3)


class ReadTest(unittest.TestCase):
    V1 = {"refs/heads/main": b"a\n", "versions/a/version.json": b'{"created_at": "2026-12-01T00:00:00Z"}'}
    V2 = {"datapackage.json": json.dumps({"resources": [{"created": "2026-12-03T00:00:00Z"}, {"created": "2026-12-05T00:00:00Z"}]}).encode()}

    def read(self, files):
        def get(url, _key):
            name = url.removeprefix(f"{check_freshness.ROOT}/kkj/")
            if name not in files:
                raise urllib.error.URLError("not found")
            return files[name]

        with patch.object(check_freshness, "get", get):
            return check_freshness.read("kkj", None).day

    def test_the_latest_version_of_v1_or_v2(self):
        self.assertEqual(self.read(self.V1), 1)
        self.assertEqual(self.read(self.V2), 5)
        self.assertEqual(self.read(self.V1 | self.V2), 5)

    def test_named_release_uses_published_time_and_skips_expired_versions(self):
        versions = {"resources": [
            {"created": "2026-12-03T00:00:00Z"},
            {"fdl:published": "2026-12-07T00:00:00Z"},
            {"fdl:published": "2026-12-08T00:00:00Z", "fdl:expired": "2026-12-09T00:00:00Z"},
        ]}
        self.assertEqual(self.read({"datapackage.json": json.dumps(versions).encode()}), 7)

    def test_withdrawn_versions_do_not_count(self):
        listed = json.loads(self.V2["datapackage.json"])["resources"]
        for withdrawn in ({}, {"created": "2026-12-09T00:00:00Z"}):
            versions = {"resources": [*listed, withdrawn | {"fdl:withdrawn": "wrong"}]}
            self.assertEqual(self.read(self.V1 | {"datapackage.json": json.dumps(versions).encode()}), 5)

    def test_neither_can_be_read(self):
        with self.assertRaises(urllib.error.URLError):
            self.read({})


class LateTest(unittest.TestCase):
    def test_within_the_limit_is_not_late(self):
        self.assertEqual(check_freshness.late({"kkj": 3}, {"kkj": 3}), {})

    def test_reported_on_the_first_late_day_and_every_7_days_after(self):
        reported = [age for age in range(0, 20) if check_freshness.late({"kkj": age}, {"kkj": 3})]
        self.assertEqual(reported, [4, 11, 18])

    def test_message_names_each_dataset(self):
        text = check_freshness.message({"kkj": 4, "poi": 11}, {"kkj": 3, "poi": 10})
        self.assertIn("- kkj: 4 days since the last version (expected within 3)", text)
        self.assertIn("- poi: 11 days", text)


if __name__ == "__main__":
    unittest.main()
