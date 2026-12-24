"""ingest.py のテスト。手元の DuckLake に単位ごとに書いて確かめる。

実行: uv run --no-project --with duckdb --with dbt-duckdb --with pyarrow python -m unittest tests.test_ingest
"""

import os
import sys
import tempfile
import threading
import unittest
import unittest.mock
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
        self.assertEqual(self.run_ingest({"a": "1"}, remove_missing=True).removed, ["b"])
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

    def test_unit_without_files_stops(self):
        with self.assertRaisesRegex(RuntimeError, "ファイルが無い"):
            ingest(TABLE, {"a": "1"}, lambda unit, out: None)


if __name__ == "__main__":
    unittest.main()
