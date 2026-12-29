"""check_shrink.py のテスト。

実行: python -m unittest discover -s tests
"""

import contextlib
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_shrink  # noqa: E402

SCHEMA = """
CREATE TABLE ducklake_snapshot (snapshot_id);
CREATE TABLE ducklake_schema (schema_id, begin_snapshot, end_snapshot, schema_name);
CREATE TABLE ducklake_table (table_id, begin_snapshot, end_snapshot, schema_id, table_name);
CREATE TABLE ducklake_column (column_id, begin_snapshot, end_snapshot, table_id, column_name, parent_column);
CREATE TABLE ducklake_data_file (data_file_id, table_id, begin_snapshot, end_snapshot, record_count);
CREATE TABLE ducklake_delete_file (delete_file_id, table_id, begin_snapshot, end_snapshot, data_file_id, delete_count);
CREATE TABLE ducklake_file_column_stats (data_file_id, table_id, column_id, null_count);
"""


def catalog() -> sqlite3.Connection:
    """snapshot 1: main.prices に 100 行 (value の null 10)。snapshot 2 で 40 行 (null 40) に作り直す。"""
    con = sqlite3.connect(":memory:")
    con.executescript(SCHEMA)
    con.execute("INSERT INTO ducklake_schema VALUES (1, 1, NULL, 'main')")
    con.execute("INSERT INTO ducklake_table VALUES (1, 1, NULL, 1, 'prices')")
    con.execute("INSERT INTO ducklake_column VALUES (1, 1, NULL, 1, 'value', NULL)")
    con.execute("INSERT INTO ducklake_data_file VALUES (1, 1, 1, 2, 100), (2, 1, 2, NULL, 30), (3, 1, 2, NULL, 20)")
    con.execute("INSERT INTO ducklake_delete_file VALUES (1, 1, 2, NULL, 2, 10)")
    con.execute("INSERT INTO ducklake_file_column_stats VALUES (1, 1, 1, 10), (2, 1, 1, 30), (3, 1, 1, 10)")
    return con


class StatsTest(unittest.TestCase):
    def test_rows_and_nulls_at_each_snapshot(self):
        con = catalog()
        self.assertEqual(check_shrink.stats(con, 1), {"main.prices": (100, {"value": 10})})
        self.assertEqual(check_shrink.stats(con, 2), {"main.prices": (40, {"value": 40})})

    def test_deletes_of_a_file_that_left_the_table_are_not_counted(self):
        """一部の行を消してあったファイルの残りの行も消すと、ファイルは表から外れ、削除ファイルは残る。"""
        con = catalog()
        con.execute("UPDATE ducklake_data_file SET end_snapshot = 3 WHERE data_file_id = 2")
        con.execute("INSERT INTO ducklake_data_file VALUES (4, 1, 3, NULL, 50)")
        con.execute("INSERT INTO ducklake_file_column_stats VALUES (4, 1, 1, 0)")
        self.assertEqual(check_shrink.stats(con, 3), {"main.prices": (70, {"value": 10})})

    def test_nulls_unknown_when_a_file_has_no_count(self):
        con = catalog()
        con.execute("UPDATE ducklake_file_column_stats SET null_count = NULL WHERE data_file_id = 3")
        self.assertEqual(check_shrink.stats(con, 2), {"main.prices": (40, {})})


class ShrunkTest(unittest.TestCase):
    def test_rows_fell_below_80_percent(self):
        found = check_shrink.shrunk({"a.t": (100, {})}, {"a.t": (79, {})}, set())
        self.assertEqual(found, ["a.t: 100 rows -> 79 rows"])

    def test_80_percent_of_the_rows_is_kept(self):
        self.assertEqual(check_shrink.shrunk({"a.t": (100, {})}, {"a.t": (80, {})}, set()), [])

    def test_column_became_null(self):
        found = check_shrink.shrunk({"a.t": (100, {"v": 5, "w": 5})}, {"a.t": (100, {"v": 100, "w": 25})}, set())
        self.assertEqual(found, ["a.t.v: 5% null -> 100% null"])

    def test_small_table_fails_only_when_it_comes_out_empty(self):
        before = {"a.files": (4, {"v": 0}), "a.codes": (99, {})}
        self.assertEqual(check_shrink.shrunk(before, {"a.files": (3, {"v": 3}), "a.codes": (1, {})}, set()), [])
        found = check_shrink.shrunk(before, {"a.files": (0, {}), "a.codes": (99, {})}, set())
        self.assertEqual(found, ["a.files: 4 rows -> 0 rows"])

    def test_rows_added_without_a_value_are_not_a_loss(self):
        self.assertEqual(check_shrink.shrunk({"a.t": (1, {"v": 0})}, {"a.t": (14, {"v": 13})}, set()), [])

    def test_values_lost_while_rows_were_added(self):
        found = check_shrink.shrunk({"a.t": (100, {"v": 0})}, {"a.t": (120, {"v": 60})}, set())
        self.assertEqual(found, ["a.t.v: 0% null -> 50% null"])

    def test_dropped_new_and_empty_tables_are_not_compared(self):
        before = {"a.gone": (10, {}), "a.empty": (0, {})}
        after = {"a.empty": (0, {}), "a.new": (0, {})}
        self.assertEqual(check_shrink.shrunk(before, after, set()), [])

    def test_new_column_is_not_compared(self):
        self.assertEqual(check_shrink.shrunk({"a.t": (10, {})}, {"a.t": (10, {"v": 10})}, set()), [])

    def test_allowed_tables_and_underscore_schemas_are_skipped(self):
        before = {"a.t": (100, {}), "a.u": (100, {}), "_source.raw": (100, {})}
        after = {"a.t": (0, {}), "a.u": (0, {}), "_source.raw": (0, {})}
        self.assertEqual(check_shrink.shrunk(before, after, {"a.t"}), ["a.u: 100 rows -> 0 rows"])
        self.assertEqual(check_shrink.shrunk(before, after, {"*"}), [])


class MainTest(unittest.TestCase):
    def test_compares_with_the_copy_when_the_catalog_was_written_again(self):
        with tempfile.TemporaryDirectory() as folder:
            working = f"{folder}/work.sqlite"

            def write(con):
                con.commit()
                with contextlib.closing(sqlite3.connect(working)) as target:
                    con.backup(target)

            before = catalog()
            before.execute("INSERT INTO ducklake_snapshot VALUES (9)")
            before.execute("UPDATE ducklake_data_file SET record_count = 1000 WHERE data_file_id = 2")
            write(before)
            copy = check_shrink.copy(working)
            after = catalog()
            after.execute("INSERT INTO ducklake_snapshot VALUES (2)")
            write(after)
            with mock.patch.dict(os.environ, {"FDL_WORKING": working, "FDL_ALLOW_SHRINK": ""}):
                with self.assertRaises(SystemExit):
                    check_shrink.main(["check", copy])
                check_shrink.main(["check", working])


if __name__ == "__main__":
    unittest.main()
