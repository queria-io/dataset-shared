"""Tests of check_fdl.py and of the v2 files in check_descriptions.py."""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_descriptions  # noqa: E402
import check_fdl  # noqa: E402
import fdl_files  # noqa: E402

TEXT = {"ja": "売上", "en": "Sales"}


def schema(kind, properties):
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"https://fdl.example/schemas/{kind}/v1.json",
        "additionalProperties": False,
        "properties": {"$schema": {}, **properties},
    }


SCHEMAS = {
    "dataset": schema("dataset", {"name": {}, "title": {"$ref": "#/$defs/text"}, "description": {}})
    | {"$defs": {"text": {"type": "object"}}},
    "schema": schema("schema", {"schema": {}, "title": {"$ref": "../dataset/v1.json#/$defs/text"}}),
    "table": schema("table", {"table": {}, "columns": {"type": "array"}, "relations": {}, "description": {"type": "string"}}),
}


class Files(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.write("datapackage.json", json.dumps({"name": "sales", "title": TEXT}))

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


class CheckFdlTest(Files):
    def test_pinned_inputs_on_older_schema(self):
        self.write("scripts/inputs.json", '{"version":1,"git":true,"https":[]}')
        doc = {"name": "sales", "dependencies": {"cao": "queria/cao@*"}}
        self.write("datapackage.json", json.dumps(doc))
        self.assertEqual(self.problems(), [])
        self.write("datapackage.json", json.dumps(doc | {"typo": 1}))
        self.assertTrue(self.problems())
        doc["dependencies"]["cao"] = "queria/other@*"
        self.write("datapackage.json", json.dumps(doc))
        self.assertTrue(self.problems())

    def problems(self):
        return check_fdl.problems(self.root, SCHEMAS.__getitem__)

    def test_files_that_follow_the_schemas(self):
        self.write("schemas/main.fdl.yml", "schema: main\ntitle: {ja: 売上}\n")
        self.write("models/orders.fdl.yml", "table: main.orders\ndescription: 2026-01-01\n")
        self.assertEqual(self.problems(), [])

    def test_candidate_checks_normalized_descriptor_without_rewriting_it(self):
        candidate = SCHEMAS | {"dataset": schema("dataset", {"id": {}, "dependencies": {"type": "object"}})}
        source = {"fdl:id": "shop", "fdl:dbt": {"manifest": "target/manifest.json"},
                  "fdl:definitions": {"vocab": "https://example.org/"}}
        self.write("datapackage.json", json.dumps(source))
        self.assertEqual(check_fdl.problems(self.root, candidate.__getitem__), [])
        self.assertEqual(fdl_files.package(self.root), source)
        self.write("datapackage.json", json.dumps(source | {"dependencies": {"vocab": "other/v@1"}}))
        self.assertIn("Conflicting", check_fdl.problems(self.root, candidate.__getitem__)[0])

    def test_says_which_file_is_wrong(self):
        self.write("schemas/main.fdl.yml", "schema: main\ntitle: Sales\n")
        self.write("models/orders.fdl.md", "---\ntable: main.orders\ncolums: []\n---\n# Guide\n")
        table, described = self.problems()
        self.assertIn("models/orders.fdl.md: the file: ", table)
        self.assertIn("colums", table)
        self.assertIn("schemas/main.fdl.yml: title: ", described)

    def test_takes_the_schemas_that_the_fdl_of_the_apply_has(self):
        for served in ("table/v1.json", "v2/table.json"):

            def answer(url, timeout, served=served):
                if not url.endswith(f"/schemas/{served}"):
                    raise HTTPError(url, 404, "Not Found", None, None)
                return io.BytesIO(json.dumps({"$id": served}).encode())

            with self.subTest(served), patch.object(check_fdl, "urlopen", answer):
                self.assertEqual(check_fdl.download("table", "cli-v2.0.0-alpha.8"), {"$id": served})

    def test_the_version_is_the_one_that_the_apply_downloads(self):
        with patch.dict(os.environ, GITHUB_REPOSITORY="queria-io/dataset-example"):
            self.assertEqual(check_fdl.tag(), "cli-v0.55.0")
            with patch.object(check_fdl, "urlopen", return_value=io.BytesIO(b"{}")) as get:
                check_fdl.download("table")
            get.assert_called_once_with(
                "https://raw.githubusercontent.com/queria-io/fdl/cli-v0.55.0/src/fdl/schemas/v2/table.json",
                timeout=60,
            )

    def test_the_build_and_shared_hold_no_descriptions(self):
        for folder in ("shared/tests", "target", ".venv/lib"):
            self.write(f"{folder}/x.fdl.yml", "wrong: 1\n")
        self.assertEqual(list(fdl_files.files(self.root)), [])


class DescriptionsTest(Files):
    def test_the_rules_apply_to_the_files_of_v2(self):
        self.write("schemas/main.fdl.yml", "schema: main\ntitle: {ja: 売上}\n")
        self.write("models/orders.fdl.yml", "table: main.orders\ntitle: {ja: 注文, en: Orders}\ncolumns:\n- name: id\n")
        found = check_descriptions.findings(self.root)
        for place in ("datapackage.json: ", "schemas/main.fdl.yml: ", "models/orders.fdl.yml: column id: no title"):
            self.assertTrue(any(line.startswith(place) for line in found), (place, found))

    def test_a_file_of_relations_alone_describes_no_table(self):
        self.write("models/orders.fdl.yml", "table: main.orders\nrelations: []\n")
        self.assertFalse([line for line in check_descriptions.findings(self.root) if "orders" in line])


if __name__ == "__main__":
    unittest.main()
