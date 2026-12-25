"""hide_internal.py のテスト。実行: uv run --no-project --with duckdb python -m unittest tests.test_hide_internal"""

import sys
import unittest
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from hide_internal import hide  # noqa: E402


class HideInternalTest(unittest.TestCase):
    def test_undescribed_tables_in_underscore_schemas_are_hidden(self):
        con = duckdb.connect()
        con.execute(
            """
            ATTACH ':memory:' AS lake;
            CREATE SCHEMA lake._tabledoc; CREATE SCHEMA lake._source; CREATE SCHEMA lake.numbers;
            CREATE TABLE lake._tabledoc.tables (schema_name VARCHAR, table_name VARCHAR, hidden BOOLEAN, sql VARCHAR);
            CREATE TABLE lake._source._units (i INT); CREATE TABLE lake._source.described (i INT);
            CREATE TABLE lake.numbers.undescribed (i INT);
            INSERT INTO lake._tabledoc.tables VALUES ('_source', 'Described', false, NULL);
            """
        )
        self.assertEqual(hide(con), ["_source._units"])
        self.assertEqual(hide(con), [])
        self.assertEqual(
            con.execute("SELECT * FROM lake._tabledoc.tables ORDER BY ALL").fetchall(),
            [("_source", "Described", False, None), ("_source", "_units", True, None)],
        )
