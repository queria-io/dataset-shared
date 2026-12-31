"""The description of a v1 catalog, as FDL v2's source files."""

import sys
import tempfile
import unittest
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import describe_v2

SQL = """
CREATE TABLE l.main.sales AS SELECT 1 AS id, 2 AS amount;
CREATE TABLE l.main."Listed" AS SELECT 1 AS id;
CREATE VIEW l.main.staged AS WITH x AS (FROM l.main."Listed" r) SELECT id FROM x;
CREATE SCHEMA l._tabledoc;
CREATE TABLE l._tabledoc.dataset AS FROM (VALUES
    ('name', 'shop'), ('language', 'ja'), ('temporal_start', '2020'), ('image', 'cover.png')) t(key, value);
CREATE TABLE l._tabledoc.descriptions AS FROM (VALUES
    ('', '', '', 'ja', '店舗', NULL, '注文'), ('', '', '', 'en', 'Shop', NULL, NULL),
    ('main', '', '', 'ja', '全体', NULL, NULL), ('main', 'sales', '', 'ja', '売上', NULL, NULL),
    ('main', 'sales', 'amount', 'ja', '金額', NULL, NULL))
    t(schema_name, table_name, column_name, language, title, title_reading, description);
CREATE TABLE l._tabledoc.topics AS FROM (VALUES ('', '', '', 'ja', '小売'))
    t(schema_name, table_name, column_name, language, topic);
CREATE TABLE l._tabledoc.synonyms AS FROM (VALUES ('main', 'sales', '', 'ja', '売り上げ'))
    t(schema_name, table_name, column_name, language, synonym);
CREATE TABLE l._tabledoc.licenses AS FROM (VALUES ('CC0-1.0', NULL, NULL, true, false, false))
    t(id, url, title, commercial_use, share_alike, attribution_required);
CREATE TABLE l._tabledoc.sources AS FROM (VALUES ('a', 'A', 'https://example.com/a'), ('b', NULL, NULL))
    t(id, title, url);
CREATE TABLE l._tabledoc.contributors AS FROM (VALUES ('x', 'X', NULL, 0)) t(id, title, url, position);
CREATE TABLE l._tabledoc.contributor_roles AS FROM (VALUES ('x', 'publisher')) t(contributor_id, role);
CREATE TABLE l._tabledoc.table_licenses AS FROM (VALUES ('', '', 'CC0-1.0', 0))
    t(schema_name, table_name, license_id, position);
CREATE TABLE l._tabledoc.table_sources AS FROM (VALUES ('main', 'sales', 'b', 0), ('main', 'sales', 'a', 1))
    t(schema_name, table_name, source_id, position);
CREATE TABLE l._tabledoc.table_areas AS FROM (VALUES ('', '', 'JP', 0)) t(schema_name, table_name, area, position);
CREATE TABLE l._tabledoc.schemas AS FROM (VALUES ('main', NULL::BOOLEAN)) t(schema_name, hidden);
CREATE TABLE l._tabledoc.columns AS FROM (VALUES
    ('main', 'sales', 'id', 0, 'order', NULL, NULL), ('main', 'sales', 'amount', NULL, NULL, 'categorical', NULL))
    t(schema_name, table_name, column_name, key_position, entity, dimension, granularity);
CREATE TABLE l._tabledoc.metrics AS FROM (VALUES ('main', 'sales', 'total', 'sum', 'amount', NULL))
    t(schema_name, table_name, metric_name, agg, expr, description);
CREATE TABLE l._tabledoc.tables AS FROM (VALUES
    ('main', 'sales', false, NULL, '2024', 'SELECT 1', 'models/sales.sql'),
    ('main', 'staged', true, NULL, NULL, NULL, 'models/staged.sql'))
    t(schema_name, table_name, hidden, temporal_start, temporal_end, sql, source_path);
CREATE TABLE l._tabledoc.table_dependencies AS FROM (VALUES
    ('main', 'sales', 'main.staged'), ('main', 'sales', 'other.main.x'))
    t(schema_name, table_name, depends_on);
CREATE TABLE l._tabledoc.files AS FROM (VALUES
    ('README.md'), ('cover.png'), ('terms.md'), ('docs/linked.md'), ('main/README.md'), ('main/sales/README.md'),
    ('main/sales/form.pdf'), ('main/sales/deep/linked.png')) t(path);
"""


class DescribeTest(unittest.TestCase):
    def catalog(self, extra=""):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        con = duckdb.connect()
        con.execute("INSTALL ducklake; LOAD ducklake")
        con.execute(f"ATTACH 'ducklake:{root}/metadata.db' AS l (DATA_PATH '{root}/moved/')")
        con.execute(SQL + extra)
        con.close()
        if (root / "moved").exists():
            (root / "moved").rename(root / "tables")
        return describe_v2.rows(root / "metadata.db", root / "tables")

    def test_everything_the_catalog_says(self):
        package, files = describe_v2.convert(*self.catalog())
        self.assertEqual(package["title"], {"ja": "店舗", "en": "Shop"})
        self.assertEqual(package["description"], {"ja": "注文"})
        self.assertEqual(package["topics"], {"ja": ["小売"]})
        self.assertEqual(package["temporal_coverage"], {"start": "2020"})
        self.assertEqual(package["spatial_coverage"], ["JP"])
        self.assertEqual(package["contributors"], [{"id": "x", "title": "X", "roles": ["publisher"]}])
        license = {"id": "CC0-1.0", "commercial_use": True, "share_alike": False, "attribution_required": False}
        self.assertEqual(package["licenses"], [license])
        self.assertEqual(package["image"], "cover.png")
        self.assertEqual(package["documents"], ["terms.md"])
        self.assertEqual(files["schemas/main.fdl.yml"]["title"], {"ja": "全体"})
        self.assertEqual(files["schemas/main.fdl.yml"]["documents"], ["main/README.md"])
        table = files["descriptions/main/sales.fdl.yml"]
        self.assertEqual(
            table,
            {
                "table": "main.sales",
                "title": {"ja": "売上"},
                "synonyms": {"ja": ["売り上げ"]},
                "primary_key": ["id"],
                "sources": [{"id": "b"}, {"id": "a", "title": "A", "url": "https://example.com/a"}],
                "temporal_coverage": {"end": "2024"},
                "columns": [
                    {"name": "id", "entity": "order"},
                    {"name": "amount", "title": {"ja": "金額"}, "dimension": "categorical"},
                ],
                "metrics": [{"name": "total", "agg": "sum", "expr": "amount"}],
                "documents": ["main/sales/README.md", "main/sales/form.pdf"],
            },
        )
        nodes = files["target/manifest.json"]["nodes"]
        self.assertEqual(nodes["main.sales"]["depends_on"], {"nodes": ["main.staged", "other.main.x"]})
        self.assertEqual(nodes["main.sales"]["config"], {"materialized": "table"})
        self.assertEqual(nodes["main.sales"]["compiled_code"], "SELECT 1")
        self.assertTrue(package["fdl:dbt"]["sql"])
        # The view is not distributed, but what it reads is known.
        self.assertEqual(nodes["main.staged"]["depends_on"], {"nodes": ["main.listed"]})
        self.assertEqual(nodes["main.staged"]["config"], {"materialized": "ephemeral"})

    def test_code_systems_of_japan_get_the_country(self):
        for before, after in (("city", "jp.city"), ("jp.city", "jp.city"), ("au.state", "au.state")):
            with self.subTest(before):
                renamed = f"UPDATE l._tabledoc.columns SET entity = '{before}' WHERE entity = 'order';"
                _, files = describe_v2.convert(*self.catalog(renamed))
                columns = files["descriptions/main/sales.fdl.yml"]["columns"]
                self.assertEqual(columns[0], {"name": "id", "entity": after})

    def test_what_a_view_reads(self):
        con = duckdb.connect()
        for sql, names in (
            ("SELECT s.id FROM {DUCKLAKE_CATALOG}.main.sales s JOIN sub.x USING (id)", ["main.sales", "sub.x"]),
            ('FROM "表" NATURAL JOIN "a b"', ["main.表", "main.a b"]),
            ("FROM other.main.sales", ["other.main.sales"]),
            ("WITH sales AS (FROM sales), b AS (FROM sales) FROM b, B", ["main.sales"]),
            ("WITH RECURSIVE r AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM r WHERE i < 3) FROM r", []),
            (
                "SELECT (SELECT max(id) FROM a) FROM b WHERE id IN (FROM c) UNION ALL FROM d",
                [f"main.{x}" for x in "abcd"],
            ),
            ("SELECT COLUMNS('i.*') FROM read_parquet('https://example.com/x.parquet')", []),
        ):
            with self.subTest(sql):
                self.assertCountEqual(describe_v2.read_by(con, "main", sql), names)

    def test_a_hidden_table_stays_hidden(self):
        extra = """CREATE TABLE l.main.raw AS SELECT 1 AS id;
            INSERT INTO l._tabledoc.tables VALUES ('main', 'raw', true, NULL, NULL, NULL, NULL);"""
        _, files = describe_v2.convert(*self.catalog(extra))
        self.assertIs(files["descriptions/main/raw.fdl.yml"]["hidden"], True)

    def test_identical_rows_are_safe_but_conflicting_columns_are_not(self):
        found, views = self.catalog("")
        expected = describe_v2.convert(found, views)
        for key in ("descriptions", "columns"):
            found[key].append(dict(found[key][-1]))
        self.assertEqual(describe_v2.convert(found, views), expected)
        found["columns"][-1]["entity"] = "other"
        with self.assertRaisesRegex(ValueError, "two column definitions"):
            describe_v2.convert(found, views)

    def test_refuses_what_would_be_lost(self):
        for extra, message in (
            ("CREATE VIEW l.main.shown AS SELECT 1 AS id;", "main.shown"),
            ("INSERT INTO l._tabledoc.descriptions VALUES ('main', 'sales', 'amount', 'ja', '額', NULL, NULL);", "two"),
        ):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                describe_v2.convert(*self.catalog(extra))


if __name__ == "__main__":
    unittest.main()
