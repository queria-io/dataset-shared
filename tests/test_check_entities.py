import sys
import unittest
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from check_entities import check, check_resolved, with_definitions


class EntityTest(unittest.TestCase):
    source = {"language": "ja", "entities": [
        {"name": "jp.city", "title": {"ja": "市", "en": "City"}, "description": {"ja": "説明"},
         "former_names": ["city"], "synonyms": ["市区"], "pattern": "[0-9]{5}"}
    ]}
    entity = {"name": "jp.city", "title": "市", "description": "説明", "fdl:formerNames": ["city"],
              "fdl:translations": {"en": {"title": "City"}}, "fdl:synonyms": ["市区"], "pattern": "[0-9]{5}"}

    def manifest(self, **changes):
        return {"languages": ["ja", "en"], "fdl:entities": [self.entity | changes]}

    def test_new_format_preserves_meaning_and_allows_rewording(self):
        check(self.manifest(title="自治体"), self.source, self.manifest())

    def test_missing_or_empty_fields_in_first_commit(self):
        for key in ("pattern", "fdl:formerNames", "fdl:synonyms", "description", "fdl:translations"):
            with self.subTest(key), self.assertRaisesRegex(RuntimeError, "jp.city"):
                check(self.manifest(**{key: {} if key.endswith("translations") else "  "}), self.source)
        with self.assertRaisesRegex(RuntimeError, "jp.city"):
            check({}, self.source)

    def test_name_only_even_when_source_also_changed(self):
        reduced = {"entities": [{"name": "jp.city"}]}
        with self.assertRaisesRegex(RuntimeError, "title.en"):
            check(reduced, reduced, self.manifest())

    def test_register_and_duplicates(self):
        entry = {"name": "x", "register": "main.codes"}
        with self.assertRaisesRegex(RuntimeError, "register"):
            check({"entities": [{"name": "x"}]}, {"entities": [entry]})
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            check({"entities": [entry, entry]})

    def test_null_in_legacy_parent_only(self):
        check({}, {"fdl:commit": "old", "entities": None})
        with self.assertRaises(ValueError):
            check({"entities": None})
        with self.assertRaises(ValueError):
            check({}, {"entities": None})

    def test_column_loses_identifier_even_when_dictionary_survives(self):
        def table(**extra):
            field = {"name": "code", **extra}
            return {"resources": [{"name": "main.city", "schema": {"fields": [field]}}]}

        old = table(entity="jp.city")
        check(table(**{"fdl:entity": "jp.city"}), old)
        with self.assertRaisesRegex(RuntimeError, "main.city.code"):
            check(table(), old)
        with self.assertRaisesRegex(RuntimeError, "main.city.code"):
            check({}, old)

    def test_add_only_missing_provider_and_require_resolution(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "city.fdl.yml").write_text("table: main.city\ncolumns: [{name: code, entity: jp.city}]\n")
        source = with_definitions(root, {})
        self.assertEqual(source["fdl:definitions"]["vocabulary"]["version"], "=1.2.0")
        for own in ({"name": "vocabulary"}, {"fdl:definitions": {"own": "url"}}, self.source):
            self.assertEqual(with_definitions(root, own), own)
        field = {"name": "code", "fdl:entity": "jp.city"}
        table = {"name": "main.city", "schema": {"fields": [field]}}
        manifest = {"resources": [table]}
        with self.assertRaisesRegex(RuntimeError, "jp.city"):
            check_resolved(manifest)
        check_resolved(manifest | {"fdl:definitions": [{"entities": ["jp.city"]}]})
        check_resolved(manifest | {"fdl:entities": [{"name": "jp.city"}]})
