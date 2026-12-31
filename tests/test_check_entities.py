import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from check_entities import check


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
