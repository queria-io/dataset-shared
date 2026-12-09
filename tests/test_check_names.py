"""check_names.py のテスト。

実行: python -m unittest discover -s tests
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_names  # noqa: E402

VOCABULARY = [
    {"name": "local_government_code", "aliases": "lg_code;municipality_code;area"},
    {"name": "latitude", "aliases": "lat"},
    {"name": "legal_entity_number", "aliases": "corporate_number"},
]
NAMES = check_names.renames(VOCABULARY)


def node(schema, name, path, alias=None, materialized="table", database="d"):
    return {
        "resource_type": "model",
        "database": database,
        "schema": schema,
        "name": name,
        "alias": alias or name,
        "original_file_path": path,
        "config": {"materialized": materialized},
    }


class ColumnTest(unittest.TestCase):
    def test_vocabulary_alias(self):
        self.assertEqual(check_names.column_problem("lg_code", NAMES), "use local_government_code")

    def test_alias_as_suffix(self):
        self.assertEqual(check_names.column_problem("office_lat", NAMES), "use office_latitude")

    def test_fixed_names(self):
        self.assertEqual(check_names.column_problem("fetched_at", NAMES), "use retrieved_at")
        self.assertEqual(check_names.column_problem("mesh1", NAMES), "use mesh_80km_code")

    def test_generic_alias_is_left(self):
        self.assertIsNone(check_names.column_problem("area", NAMES))

    def test_official_name_passes(self):
        self.assertIsNone(check_names.column_problem("local_government_code", NAMES))
        self.assertIsNone(check_names.column_problem("latitude", NAMES))

    def test_not_snake_case(self):
        self.assertEqual(check_names.column_problem("緯度", NAMES), "not snake_case")
        self.assertEqual(check_names.column_problem("stopLat", NAMES), "not snake_case")


class TableTest(unittest.TestCase):
    def test_schema_prefix(self):
        self.assertIn("starts with plans_", check_names.table_problem("plans", "plans_pages", "d"))

    def test_dataset_and_layer_prefix(self):
        self.assertIn("starts with mart_", check_names.table_problem("main", "mart_x", "d"))
        self.assertIn("starts with d_", check_names.table_problem("s", "d_x", "d"))

    def test_raw_table_published(self):
        self.assertIn("raw table is published", check_names.table_problem("s", "raw_x", "d"))

    def test_plain_name_passes(self):
        self.assertIsNone(check_names.table_problem("plans", "pages", "d"))


class ProblemsTest(unittest.TestCase):
    def test_reads_columns_and_skips_ephemeral_and_standard(self):
        root = Path(tempfile.mkdtemp())
        (root / "models/s/mart").mkdir(parents=True)
        (root / "models/s/mart/x.tabledoc.yml").write_text("columns:\n  - name: lg_code\n  - name: name\n")
        (root / "models/s/mart/stops.tabledoc.yml").write_text("columns:\n  - name: stopLat\n")
        (root / "models/s/raw").mkdir(parents=True)
        (root / "models/s/raw/raw_kept.tabledoc.yml").write_text("hidden: true\n")
        manifest = {
            "nodes": {
                "a": node("s", "x", "models/s/mart/x.sql"),
                "b": node("s", "raw_x", "models/s/raw/raw_x.sql", materialized="ephemeral"),
                "c": node("s", "stops", "models/s/mart/stops.sql"),
                "d": node("main", "y", "models/main/mart/y.sql"),
                "e": node("s", "z", "models/s/mart/z.sql", database="other"),
                "f": node("s", "raw_kept", "models/s/raw/raw_kept.sql"),
                "g": node("s", "int_x", "models/s/intermediate/int_x.sql"),
            }
        }
        found = check_names.problems(manifest, "d", root, NAMES, ["s.stops"])
        self.assertEqual(
            found,
            ["main.y: schema main; name the schema after the topic", "s.x.lg_code: use local_government_code"],
        )


if __name__ == "__main__":
    unittest.main()
