"""scripts/checks.py のテスト。

実行: uv run --no-project python -m unittest discover -s tests
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import checks  # noqa: E402

SQL = "-- Parts add up to the total.\n--\n-- Checked for every year.\nSELECT 1 WHERE false"
MANIFEST = {
    "nodes": {
        "model.x.population": {"resource_type": "model", "schema": "census", "name": "population", "config": {"materialized": "table"}},
        "model.x.stg": {"resource_type": "model", "schema": "census", "name": "stg", "config": {"materialized": "ephemeral"}},
        "test.x.totals": {
            "resource_type": "test",
            "name": "totals",
            "raw_code": SQL,
            "compiled_code": "SELECT 1 WHERE false",
            "depends_on": {"nodes": ["model.x.stg", "model.x.population"]},
        },
        "test.x.unrun": {"resource_type": "test", "name": "unrun", "raw_code": "SELECT 1"},
    }
}
RESULTS = {
    "results": [
        {"unique_id": "model.x.population", "status": "success", "execution_time": 3.0},
        {"unique_id": "test.x.totals", "status": "pass", "execution_time": 1.234},
    ]
}


class Checks(unittest.TestCase):
    def test_lists_the_tests_that_ran(self):
        self.assertEqual(
            checks.checks(MANIFEST, RESULTS),
            [
                {
                    "name": "totals",
                    "description": "Parts add up to the total.\n\nChecked for every year.",
                    "tables": ["census.population"],
                    "status": "pass",
                    "seconds": 1.23,
                    "sql": "SELECT 1 WHERE false",
                }
            ],
        )

    def test_a_test_without_a_comment_has_no_description(self):
        self.assertEqual(checks.description("SELECT 1"), "")


if __name__ == "__main__":
    unittest.main()
