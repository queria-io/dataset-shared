import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_entities
import fdl_files
import rdf_metadata


class MetadataTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = {"entities": [{"name": "jp.law", "title": {"ja": "法令", "en": "Law"},
                                     "register": {"table": "main.laws", "column": "law_id", "label": "title"}}]}
        self.guide = self.root / "laws.fdl.md"
        self.guide.write_text(
            "---\ntable: main.laws\ncolumns:\n  - {name: law_id, role: entity, entity: jp.law}\n"
            "  - {name: title, entity: jp.law, form: name}\n---\n# 法令\n---\nBody\n"
        )
        self.field = {"name": "law_id", "rdfType": "https://queria.io/ns#jp.law"}
        self.table = {"name": "main.laws", "queria:register": {"column": "law_id", "label": "title"},
                      "schema": {"fields": [self.field, {"name": "title"}]}}

    def test_markdown_body_local_definition_and_register_survive(self):
        package = rdf_metadata.stage(self.root, self.source)
        self.assertEqual(package, {"queria:entities": [{"name": "jp.law", "title": {"ja": "法令", "en": "Law"}}]})
        self.assertEqual(package, rdf_metadata.convert(self.source, None))
        self.assertTrue(self.guide.read_text().endswith("---\n# 法令\n---\nBody\n"))
        doc = fdl_files.parse(self.guide)
        self.assertEqual(doc["columns"][0], self.field)
        self.assertEqual(doc["columns"][1]["queria:form"], "name")
        self.assertEqual(doc["queria:register"], self.table["queria:register"])
        self.assertEqual(package, rdf_metadata.stage(self.root, package))
        manifest = package | {"resources": [self.table]}
        check_entities.check(manifest, self.source)
        check_entities.check_resolved(manifest)
        self.assertIn("register", self.source["entities"][0])

    def test_refuse_to_invent_register_or_lose_column_type(self):
        self.field["entity"] = "jp.city"
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            rdf_metadata.term(self.field)
        self.source["entities"][0]["register"]["column"] = "missing"
        with self.assertRaisesRegex(ValueError, "register"):
            rdf_metadata.stage(self.root, self.source)
        self.assertIn("entity: jp.law", self.guide.read_text())

    def test_register_without_definition_stays_a_reference(self):
        del self.source["entities"][0]["title"]
        self.assertEqual(rdf_metadata.stage(self.root, self.source), {})
        manifest = {"resources": [self.table]}
        check_entities.check(manifest, self.source)
        with self.assertRaisesRegex(RuntimeError, "Unresolved"):
            check_entities.check_resolved(manifest)
        self.table["queria:register"]["label"] = "missing"
        with self.assertRaisesRegex(ValueError, "register label"):
            check_entities.check(manifest)

    def test_local_label_registers_preserve_identity_without_vocabulary(self):
        tables = [{"name": "main." + name, "queria:register": {"column": "id", "label": "title"},
                   "schema": {"fields": [{"name": "id"}, {"name": "title"}]}}
                  for name in ("cities5", "cities6", "prefectures")]
        package = {"resources": tables}
        self.assertEqual(rdf_metadata.validate(package), set())
        check_entities.check(package, package)
        check_entities.check_resolved(package)
        with self.assertRaisesRegex(RuntimeError, "Missing table registers"):
            check_entities.check({"resources": tables[:2]}, package)
        for ref, error in [({"column": "id"}, "identifier"),
                           ({"column": "other", "label": "title"}, "identifier"),
                           ({"column": "id", "label": "other"}, "label")]:
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, error):
                rdf_metadata.validate({"resources": [tables[0] | {"queria:register": ref}]})
        self.field.pop("rdfType")
        with self.assertRaisesRegex(RuntimeError, "Missing definitions"):
            check_entities.check({"resources": [self.table]}, self.source)

    def test_dimension_only_moves_for_detached_builds(self):
        field = {"name": "kind", "dimension": "categorical"}
        tables = [{"table": "main.pages", "columns": [field]}]
        rdf_metadata.convert({}, tables)
        self.assertIn("dimension", field)
        rdf_metadata.convert({}, tables, detached=True)
        self.assertEqual(field, {"name": "kind", "queria:dimension": "categorical"})
        field["dimension"] = "continuous"
        with self.assertRaisesRegex(ValueError, "Conflicting dimension"):
            rdf_metadata.convert({}, tables, detached=True)

    def test_relations_need_real_code_columns(self):
        link = {"subject": "law_id", "property": "example", "object": "country"}
        path = self.root / "more.fdl.yml"
        path.write_text(json.dumps({"table": "main.laws", "relations": [link],
                                    "columns": [{"name": "country", "entity": "country"}]}))
        rdf_metadata.stage(self.root, self.source)
        table = fdl_files.parse(path)
        self.assertEqual(table["queria:relations"], [link])
        self.assertEqual(table["columns"][0]["rdfType"], "https://queria.io/ns#country")
        self.table["queria:relations"] = [link]
        manifest = {"resources": [self.table]}
        with self.assertRaisesRegex(ValueError, "Missing identifier"):
            check_entities.check(manifest)
        self.table["schema"]["fields"].extend(table["columns"])
        check_entities.check(manifest)
        self.table["schema"]["fields"][-1]["queria:form"] = "name"
        with self.assertRaisesRegex(ValueError, "Missing identifier"):
            check_entities.check(manifest)

    def test_only_known_namespace_and_class_become_short_names(self):
        mapped = {"columns": [{"name": "code", "entity": "country", "rdfType": "https://schema.org/Country"}],
                  "table": "main.codes"}
        rdf_metadata.convert({}, [mapped])
        self.assertEqual(mapped["columns"][0], {"name": "code", "rdfType": "https://schema.org/Country"})
        self.assertEqual(rdf_metadata.term({"rdfType": "https://schema.org/Country"}), "country")
        self.assertEqual(rdf_metadata.term({"rdfType": "https://queria.io/ns#country"}), "country")
        for url in ("https://example.org/ns#jp.city", "https://schema.org/City"):
            self.assertEqual(rdf_metadata.term({"rdfType": url}), url)
            check_entities.check_resolved({"resources": [{"name": "main.t", "schema": {
                "fields": [{"name": "city", "rdfType": url}]}}]})
        with self.assertRaisesRegex(ValueError, "Invalid rdfType"):
            rdf_metadata.term({"rdfType": "jp.city"})

    def test_feature_probe_never_requires_migrate_on_older_versions(self):
        with patch("upstreams.unified", return_value=False), patch("subprocess.check_output") as cmd:
            self.assertFalse(rdf_metadata.supported("old-cli"))
            cmd.assert_not_called()
        with patch("upstreams.unified", return_value=True), patch("subprocess.check_output", return_value="rdfType"):
            self.assertTrue(rdf_metadata.supported("new-cli"))

    def test_offline_pull_request_check_follows_moved_register(self):
        import subprocess
        from contextlib import chdir

        def git(*args):
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
                           cwd=self.root, check=True, capture_output=True)

        package = self.root / "datapackage.json"
        package.write_text(json.dumps(self.source))
        git("init", "-q")
        git("add", ".")
        git("commit", "-m", "legacy")
        package.write_text(json.dumps(rdf_metadata.stage(self.root, self.source)))
        git("commit", "-am", "rdfType")
        with chdir(self.root):
            old = check_entities.at("HEAD~1", package.name)
            new = check_entities.at("HEAD", package.name)
        check_entities.check(new, old)
        with self.assertRaisesRegex(RuntimeError, "register"):
            check_entities.check(json.loads(package.read_text()), new)

    def test_yaml_preserves_plain_string_and_rejects_duplicate_keys(self):
        path = self.root / "values.fdl.yml"
        path.write_text("table: main.values\ncolumns: [{name: no, entity: jp.law, title: yes}]\n")
        rdf_metadata.stage(self.root, {})
        self.assertEqual(fdl_files.parse(path)["columns"][0]["title"], "yes")
        path.write_text("table: main.values\ncolumns: [{name: id, entity: jp.law, entity: jp.city}]\n")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            rdf_metadata.stage(self.root, {})
