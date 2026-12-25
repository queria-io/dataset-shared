"""ingest.py のテスト。手元の DuckLake に単位ごとに書いて確かめる。

実行: uv run --no-project --with duckdb --with dbt-duckdb --with pyarrow python -m unittest tests.test_ingest
"""

import os
import sys
import tempfile
import threading
import unittest
import unittest.mock
from datetime import date
from pathlib import Path

import duckdb

# データセットリポと同じく shared パッケージとして読む
PACKAGE_DIR = Path(tempfile.mkdtemp())
(PACKAGE_DIR / "shared").symlink_to(Path(__file__).resolve().parents[1])
sys.path.insert(0, str(PACKAGE_DIR))

from shared import ingest as module  # noqa: E402
from shared.ingest import ingest  # noqa: E402

TABLE = "lake._source.small_area"


class IngestTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        patches = [
            unittest.mock.patch.object(module, "FILES", self.dir / "ingest"),
            unittest.mock.patch.dict(
                os.environ, {"FDL_WORKING": str(self.dir / "work.sqlite"), "FDL_DATA_PATH": f"{self.dir}/data/"}
            ),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("FDL_REMOTE", None)
        self.fetched = []
        self.sql = {}

    def fetch(self, unit, out):
        self.fetched.append(unit)
        query = self.sql.get(unit, f"select '{unit}' as area, 1.0 as value")
        duckdb.sql(query).write_parquet(str(out / "0.parquet"))

    def run_ingest(self, units, **options):
        self.fetched.clear()
        return ingest(TABLE, units, self.fetch, **options)

    def rows(self, sql=f"select * exclude (_unit) from {TABLE} order by all"):
        with module.working_catalog("lake") as con:
            return con.execute(sql).fetchall()

    def test_only_changed_units_are_fetched_and_replaced(self):
        self.run_ingest({"a": "1", "b": "1", "c": None})
        self.sql["b"] = "select 'b' as area, 2.0 as value"
        result = self.run_ingest({"a": "1", "b": "2", "c": None})
        self.assertEqual(self.fetched, ["b", "c"])
        self.assertEqual((result.loaded, result.unchanged), (["b", "c"], ["a"]))
        self.assertEqual(self.rows(), [("a", 1.0), ("b", 2.0), ("c", 1.0)])

    def test_failure_keeps_the_previous_rows_of_the_unit(self):
        self.run_ingest({"a": "1", "b": "1"})
        self.sql["b"] = "select 'b' as area, 'x' as value"
        with self.assertRaisesRegex(RuntimeError, "value: 型が"):
            self.run_ingest({"a": "1", "b": "2"})
        self.assertEqual(self.rows(), [("a", 1.0), ("b", 1.0)])
        self.assertEqual(self.rows("select version from lake._source._units where unit = 'b'"), [("1",)])

    def test_failure_while_inserting_rolls_back_the_delete(self):
        self.run_ingest({"a": "1"})
        with unittest.mock.patch.object(module, "_record", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_ingest({"a": "2"})
        self.assertEqual(self.rows(), [("a", 1.0)])

    def test_fetched_files_are_reused_after_a_failure(self):
        with unittest.mock.patch.object(module, "_replace", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.run_ingest({"a": "1"})
        self.run_ingest({"a": "1"})
        self.assertEqual(self.fetched, [])
        self.assertEqual(self.rows(), [("a", 1.0)])

    def test_new_columns_and_struct_fields_are_added(self):
        self.sql["a"] = "select 1.0 as value, {'code': '1'} as meta"
        self.sql["b"] = "select {'code': '2', 'parent': '1'} as meta, '人' as unit, 2.0 as value"
        self.run_ingest({"a": "1", "b": "1"})
        self.assertEqual(
            self.rows(f"select value, meta, unit from {TABLE} order by value"),
            [(1.0, {"code": "1", "parent": None}, None), (2.0, {"code": "2", "parent": "1"}, "人")],
        )
        # 列の少ない単位は、表にある残りの列が NULL になる
        self.run_ingest({"a": "2", "b": "1"})
        self.assertEqual(self.rows(f"select meta, unit from {TABLE} where value = 1"), [({"code": "1", "parent": None}, None)])

    def test_refresh_remove_and_deadline(self):
        self.run_ingest({"a": "1", "b": "1"})
        self.assertEqual(self.run_ingest({"a": "1", "b": "1"}, refresh=True).loaded, ["a", "b"])
        self.assertEqual(self.fetched, ["a", "b"])
        self.assertEqual(self.run_ingest({"a": "1"}).removed, [])
        self.assertEqual(self.run_ingest({"a": "1"}, remove_missing=True, max_removed=0.5).removed, ["b"])
        self.assertEqual(self.rows(), [("a", 1.0)])
        self.assertEqual(self.run_ingest({"a": "2", "c": "1"}, max_minutes=-1).remaining, ["a", "c"])
        with self.assertRaisesRegex(RuntimeError, "空"):
            self.run_ingest({}, remove_missing=True)

    def test_workers_fetch_at_the_same_time_and_insert_in_order(self):
        together = threading.Barrier(3, timeout=10)

        def fetch(unit, out):
            together.wait()  # 3 つがそろうまで進まない
            with duckdb.connect() as con:
                con.sql(f"select '{unit}' as area").write_parquet(str(out / "0.parquet"))

        result = ingest(TABLE, dict.fromkeys("abcdef", "1"), fetch, workers=3)
        self.assertEqual(result.loaded, list("abcdef"))
        self.assertEqual(self.rows(), [(unit,) for unit in "abcdef"])

    def test_failed_fetch_keeps_the_units_before_it(self):
        def fetch(unit, out):
            if unit == "b":
                raise RuntimeError("503")
            with duckdb.connect() as con:
                con.sql(f"select '{unit}' as area").write_parquet(str(out / "0.parquet"))

        with self.assertRaisesRegex(RuntimeError, "503"):
            ingest(TABLE, dict.fromkeys("abc", "1"), fetch, workers=2)
        self.assertEqual(self.rows(), [("a",)])

    def test_failed_units_keep_their_rows_and_are_fetched_again(self):
        self.run_ingest(dict.fromkeys("abcd", "1"))
        self.sql = {"a": "select 'new' as area, 2.0 as value", "b": "select broken"}
        result = self.run_ingest({"a": "2", "b": "2", "c": "1", "d": "1"}, max_failed=0.25)
        self.assertEqual((result.loaded, result.failed), (["a"], ["b"]))
        self.assertEqual(self.rows(), [("b", 1.0), ("c", 1.0), ("d", 1.0), ("new", 2.0)])
        del self.sql["b"]
        self.assertEqual(self.run_ingest({"a": "2", "b": "2", "c": "1", "d": "1"}).loaded, ["b"])

    def test_unit_that_lost_most_rows_is_not_replaced(self):
        self.sql["a"] = "select range as value from range(10)"
        self.run_ingest({"a": "1"})
        self.sql["a"] = "select range as value from range(4)"
        with self.assertRaisesRegex(RuntimeError, "10 から 4"):
            self.run_ingest({"a": "2"})
        self.assertEqual(len(self.rows()), 10)
        self.run_ingest({"a": "2"}, min_rows=0)
        self.assertEqual((self.fetched, len(self.rows())), (["a"], 4))

    def test_removing_many_units_stops(self):
        self.run_ingest(dict.fromkeys("abcd", "1"))
        with self.assertRaisesRegex(RuntimeError, "4 単位のうち 2"):
            self.run_ingest(dict.fromkeys("ab", "1"), remove_missing=True)
        self.assertEqual(len(self.rows()), 4)

    def test_removed_unit_keeps_its_record_and_is_fetched_when_it_returns(self):
        self.run_ingest({"a": "1", "b": "1"})
        # removed_at の列が無かったころの表
        self.rows("alter table lake._source._units drop column removed_at")
        for _ in range(2):
            self.run_ingest({"a": "1"}, remove_missing=True, max_removed=0.5)
        units = "select unit, rows, removed_at >= loaded_at from lake._source._units order by unit"
        self.assertEqual(self.rows(units), [("a", 1, None), ("b", 1, True)])
        self.assertEqual(self.run_ingest({"a": "1", "b": "1"}).loaded, ["b"])
        self.assertEqual(self.rows(units), [("a", 1, None), ("b", 1, None)])
        self.assertEqual(self.rows(), [("a", 1.0), ("b", 1.0)])

    def test_unchanged_units_record_when_they_were_checked(self):
        self.run_ingest({"a": "1"})
        self.run_ingest({"a": "1"})
        self.assertEqual(self.rows("select rows, checked_at > loaded_at from lake._source._units"), [(1, True)])

    def test_periods(self):
        self.assertEqual(
            module.periods(date(2025, 11, 5), refetch_days=30, today=date(2026, 2, 10)),
            {"2025-11": "settled", "2025-12": "settled", "2026-01": None, "2026-02": None},
        )
        self.assertEqual(
            module.periods(date(2025, 1, 1), "year", refetch_days=0, today=date(2026, 2, 10)),
            {"2025": "settled", "2026": None},
        )

    def test_unit_without_files_stops(self):
        with self.assertRaisesRegex(RuntimeError, "ファイルが無い"):
            ingest(TABLE, {"a": "1"}, lambda unit, out: None)


if __name__ == "__main__":
    unittest.main()
