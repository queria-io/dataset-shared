"""check_stats.py のテスト。

実行: python -m unittest discover -s tests
"""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_stats  # noqa: E402

SCHEMA = """
CREATE TABLE ducklake_schema (schema_id, begin_snapshot, end_snapshot, schema_name, path, path_is_relative);
CREATE TABLE ducklake_table (table_id, begin_snapshot, end_snapshot, schema_id, table_name, path, path_is_relative);
CREATE TABLE ducklake_column (column_id, begin_snapshot, end_snapshot, table_id, column_name, column_type, parent_column);
CREATE TABLE ducklake_data_file (data_file_id, table_id, begin_snapshot, end_snapshot, path, path_is_relative);
CREATE TABLE ducklake_file_column_stats (data_file_id, table_id, column_id, min_value, max_value);
"""

COLUMNS = [
    (1, "amount", "decimal(38,4)"),
    (2, "year", "int32"),
    (3, "ratio", "float64"),
    (4, "day", "date"),
    (5, "name", "varchar"),
    (6, "empty", "int64"),
]


def catalog(root: Path, stats: dict[int, tuple[str | None, str | None]]) -> sqlite3.Connection:
    """main.prices の 1 ファイル（行グループ 3 つ）と、列ごとの最小値・最大値 ``stats`` を持つカタログ。"""
    folder = root / "main" / "prices"
    folder.mkdir(parents=True)
    duckdb.connect().execute(
        f"""
        COPY (
            SELECT (i - 3000)::decimal(38,4) AS amount, (2000 + i % 20)::int AS year, i / 7 AS ratio,
                   date '2020-01-01' + i::int AS day, 'n' || i AS name, NULL::bigint AS empty
            FROM range(6000) AS t(i)
        ) TO '{folder / "a.parquet"}' (FORMAT parquet, ROW_GROUP_SIZE 2048)
        """
    )
    con = sqlite3.connect(":memory:")
    con.executescript(SCHEMA)
    con.execute("INSERT INTO ducklake_schema VALUES (1, 1, NULL, 'main', 'main/', 1)")
    con.execute("INSERT INTO ducklake_table VALUES (1, 1, NULL, 1, 'prices', 'prices/', 1)")
    con.executemany("INSERT INTO ducklake_column VALUES (?, 1, NULL, 1, ?, ?, NULL)", COLUMNS)
    con.execute("INSERT INTO ducklake_data_file VALUES (1, 1, 2, NULL, 'a.parquet', 1)")
    con.executemany(
        "INSERT INTO ducklake_file_column_stats VALUES (1, 1, ?, ?, ?)",
        [(column, low, high) for column, (low, high) in stats.items()],
    )
    return con


RIGHT = {
    1: ("-3000.0000", "2999.0000"),
    2: ("2000", "2019"),
    3: ("0.0", "857.0"),
    4: ("2020-01-01", "2036-06-04"),
    5: ("n0", "n999"),
    6: (None, None),
}


class CheckTest(unittest.TestCase):
    def check(self, stats, held=()):
        with tempfile.TemporaryDirectory() as folder:
            return check_stats.check(catalog(Path(folder), stats), {f"{folder}/{path}" for path in held}, f"{folder}/")

    def test_right_statistics_pass(self):
        self.assertEqual(self.check(RIGHT), ([], []))

    def test_one_row_group_written_as_the_file_fails(self):
        found, unread = self.check({**RIGHT, 1: ("-952.0000", "1095.0000")})
        self.assertEqual(unread, [])
        self.assertEqual(len(found), 1)
        self.assertIn("main.prices.amount: the catalog says -952.0000 to 1095.0000", found[0])
        self.assertIn("the file holds -3000.0000 to 2999.0000", found[0])

    def test_each_compared_type_fails(self):
        wrong = {**RIGHT, 2: ("2001", "2019"), 3: ("0.0", "100.0"), 4: ("2020-01-01", "2030-01-01")}
        found, _ = self.check(wrong)
        self.assertEqual(sorted(line.split(":")[0] for line in found), ["main.prices.day", "main.prices.ratio", "main.prices.year"])

    def test_text_is_not_compared(self):
        self.assertEqual(self.check({**RIGHT, 5: ("a", "b")}), ([], []))

    def test_files_of_earlier_versions_are_not_compared(self):
        self.assertEqual(self.check({**RIGHT, 1: ("0.0000", "1.0000")}, held=["main/prices/a.parquet"]), ([], []))

    def test_a_file_that_cannot_be_read_is_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            con = catalog(Path(folder), RIGHT)
            (Path(folder) / "main" / "prices" / "a.parquet").unlink()
            found, unread = check_stats.check(con, set(), f"{folder}/")
        self.assertEqual(found, [])
        self.assertEqual(len(unread), 1)

    def test_the_token_is_set_before_a_file_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            con = catalog(Path(folder), RIGHT)
            seen = []
            check_stats.check(con, set(), f"{folder}/", seen.append)
            check_stats.check(con, {f"{folder}/main/prices/a.parquet"}, f"{folder}/", seen.append)
        self.assertEqual([type(each) for each in seen], [duckdb.DuckDBPyConnection])


class TypeTest(unittest.TestCase):
    def test_types(self):
        self.assertEqual(check_stats.sql_type("int64"), "BIGINT")
        self.assertEqual(check_stats.sql_type("decimal(38,4)"), "decimal(38,4)")
        self.assertIsNone(check_stats.sql_type("varchar"))
        self.assertIsNone(check_stats.sql_type("timestamp"))


if __name__ == "__main__":
    unittest.main()
