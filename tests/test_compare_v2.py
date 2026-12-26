"""What compare_v2 calls a difference between v1 and v2."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import compare_v2

TABLE = {"rows": 2, "columns": [("id", "INTEGER")], "files": [("a.parquet", 10)]}


class DifferencesTest(unittest.TestCase):
    def found(self, new):
        return list(compare_v2.differences({"main.t": TABLE}, new))

    def test_the_same(self):
        self.assertEqual(self.found({"main.t": dict(TABLE)}), [])

    def test_each_kind(self):
        self.assertEqual(self.found({}), ["main.t: only in v1"])
        self.assertEqual(self.found({"main.t": TABLE | {"rows": 1}}), ["main.t: 2 rows in v1, 1 in v2"])
        self.assertIn("1 columns differ", self.found({"main.t": TABLE | {"columns": []}})[0])
        self.assertIn("2 files differ", self.found({"main.t": TABLE | {"files": [("a.parquet", 11)]}})[0])

    def test_types_that_iceberg_lacks(self):
        kinds = {"TINYINT": "INTEGER", "JSON": "VARCHAR"}
        kinds |= {"STRUCT(a USMALLINT, b DATE)[]": "STRUCT(a INTEGER, b DATE)[]"}
        kinds |= {k: "GEOMETRY('OGC:CRS84')" for k in ("GEOMETRY", "GEOMETRY('OGC:CRS84')")}
        kinds |= {"GEOMETRY('EPSG:6677')": "GEOMETRY('EPSG:6677')"}
        self.assertEqual({k: compare_v2.in_iceberg(k) for k in kinds}, kinds)


class DuckLakeTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.con = self.enterContext(compare_v2.duckdb.connect())
        self.con.execute("INSTALL ducklake; LOAD ducklake")
        self.con.execute(f"ATTACH 'ducklake:{folder}/c.db' AS l (DATA_PATH '{folder}/d', DATA_INLINING_ROW_LIMIT 5)")
        self.con.execute("CREATE TABLE l.t AS SELECT range AS id FROM range(1000)")

    def test_a_view_is_a_difference(self):
        before = compare_v2.tables(self.con, "l")
        self.con.execute("CREATE VIEW l.v AS SELECT id FROM l.t")
        after = compare_v2.tables(self.con, "l")
        for found in (before, after):
            found["main.t"]["files"] = []
        self.assertEqual(list(compare_v2.differences(after, before)), ["main.v: only in v1"])

    def test_only_hidden_views_are_left_out(self):
        self.con.execute("CREATE VIEW l.staged AS FROM l.t; CREATE VIEW l.shown AS FROM l.t")
        self.assertEqual(compare_v2.distributed(self.con, "l").keys(), {"main.t", "main.staged", "main.shown"})
        self.con.execute("CREATE SCHEMA l._tabledoc")
        self.con.execute(
            """CREATE TABLE l._tabledoc.tables AS FROM (VALUES ('main', 'staged', true), ('main', 't', true),
            ('main', 'shown', false)) x(schema_name, table_name, hidden)"""
        )
        self.assertEqual(compare_v2.distributed(self.con, "l").keys(), {"main.t", "main.shown"})

    def test_rows_in_the_catalog_are_found(self):
        self.assertEqual(compare_v2.inlined(self.con, "l"), set())
        self.con.execute("CREATE TABLE l.deleted AS SELECT range AS id FROM range(1000)")
        self.con.execute("DELETE FROM l.deleted WHERE id = 5")
        self.con.execute("INSERT INTO l.t VALUES (-1)")
        self.assertEqual(compare_v2.inlined(self.con, "l"), {"main.t", "main.deleted"})


if __name__ == "__main__":
    unittest.main()
