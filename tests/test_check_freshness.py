"""check_freshness.py のテスト。

実行: python -m unittest discover -s tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_freshness  # noqa: E402


class LimitsTest(unittest.TestCase):
    def test_comments_and_blank_lines_are_skipped(self):
        self.assertEqual(check_freshness.limits("# daily\nkkj 3\n\npoi 10 # weekly\n"), {"kkj": 3, "poi": 10})

    def test_the_list_in_the_repository_is_read(self):
        text = (Path(__file__).resolve().parents[1] / "freshness.txt").read_text()
        self.assertEqual(check_freshness.limits(text)["e_stat"], 3)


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
