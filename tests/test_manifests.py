"""Tests of manifests.py and of what check_description.py takes from a manifest."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_description  # noqa: E402
import manifests  # noqa: E402

FILES = {"fdl:files": [{"path": "tables/a.parquet"}]}
# One dataset, as fdl wrote it before 2.0.0 and as it does since.
BEFORE = {
    "fdl:id": "a",
    "language": "ja",
    "resources": [
        FILES
        | {
            "name": "main.sales",
            "title": {"ja": "売上", "en": "Sales"},
            "fdl:sql": "SELECT 1",
            "schema": {"fields": [{"name": "id", "title": "番号"}, {"name": "n", "description": {"en": "Number"}}]},
        },
        FILES | {"name": "main.raw", "hidden": True, "schema": {"fields": []}},
    ],
}
SINCE = {
    "id": "a",
    "languages": ["ja", "en"],
    "resources": [
        FILES
        | {
            "name": "main.sales",
            "title": "売上",
            "fdl:translations": {"en": {"title": "Sales", "keywords": ["sales"]}},
            "fdl:sql": "SELECT 1",
            "schema": {
                "fields": [
                    {"name": "id", "title": "番号"},
                    {"name": "n", "fdl:translations": {"en": {"description": "Number"}}},
                ]
            },
        },
        FILES | {"name": "main.raw", "fdl:hidden": True, "schema": {"fields": []}},
    ],
}


class ManifestsTest(unittest.TestCase):
    def test_both_forms_say_the_same(self):
        for manifest in (BEFORE, SINCE):
            self.assertEqual(manifests.dataset_id(manifest), "a")
            self.assertEqual([manifests.hidden(r) for r in manifest["resources"]], [False, True])
            self.assertEqual(manifests.unread(manifest, None), ["main.sales"])
        before, since = map(check_description.described_in, (BEFORE, SINCE))
        self.assertEqual(before, since)
        self.assertEqual(before.texts, {("main.sales", "ja"), ("main.sales", "en")})

    def test_a_table_whose_keys_were_all_checked_is_read(self):
        for unchecked, unread in (([], []), (["foreign_keys"], ["main.sales"])):
            table = FILES | {"name": "main.sales", "fdl:profile": {}, "fdl:unchecked": unchecked}
            self.assertEqual(manifests.unread({"resources": [table]}, None), unread)

    def test_restored_parent_checks_only_unprofiled_tables_at_its_own_snapshot(self):
        commit = "01912345-6789-7890-aaaa-0123456789ab"
        manifest = {"resources": [
            {"name": "main.a", "type": "table", "fdl:profile": {}},
            {"name": "main.old", "fdl:files": []},
            {"name": "main.b", "type": "table"},
        ]}
        base = "https://example.org/demo/"
        location = base + f"catalog/{commit}/main.b"
        metadata = {"location": location, "current-snapshot-id": 2, "snapshots": [
            {"snapshot-id": 1, "summary": {"total-data-files": "1"}},
            {"snapshot-id": 2, "summary": {"total-data-files": "0"}},
        ]}

        def read(key):
            self.assertEqual(key, f"rest/{commit}/v1/namespaces/main/tables/b")
            return json.dumps({"metadata": metadata, "metadata-location": location + "/metadata/v1.metadata.json"}).encode()

        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / commit
            folder.mkdir()
            self.assertEqual(manifests.unread(manifest, folder, read, base), [])
            with self.assertRaisesRegex(ValueError, "Iceberg location"):
                manifests.unread(manifest, folder, read, base + "other/")
            metadata["current-snapshot-id"] = 1
            self.assertEqual(manifests.unread(manifest, folder, read, base), ["main.b"])
            with self.assertRaisesRegex(ValueError, "Missing parent table"):
                manifests.unread(manifest, folder, lambda _: None)
            metadata["current-snapshot-id"] = 3
            with self.assertRaisesRegex(ValueError, "snapshot"):
                manifests.unread(manifest, folder, read, base)
            with self.assertRaises(FileNotFoundError):
                manifests.unread(manifest, folder)
            (folder / "catalog").mkdir()
            with self.assertRaises(FileNotFoundError):
                manifests.unread(manifest, folder, read, base)

    def test_a_local_commit_tells_the_files_of_a_table_in_its_iceberg_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, files in (("main.sales", "2"), ("main.empty", "0")):
                metadata = root / "catalog" / name / "metadata/v1.metadata.json"
                metadata.parent.mkdir(parents=True)
                metadata.write_text(json.dumps({"snapshots": [{"summary": {"total-data-files": files}}]}))
            tables = [{"name": name, "type": "table"} for name in ("main.sales", "main.empty")]
            self.assertEqual(manifests.unread({"resources": tables}, root), ["main.sales"])

    def test_the_schemas_of_2_0_0_are_named(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "models").mkdir()
            texts = {
                "datapackage.json": '{"$schema": "https://fdl.queria.io/schemas/%s.json"}',
                "models/a.fdl.yml": "$schema: https://fdl.queria.io/schemas/%s.json\ntable: main.a\n",
                "models/b.fdl.md": "---\n$schema: https://fdl.queria.io/schemas/%s.json\n---\n",
            }
            kinds = dict(zip(texts, ("dataset", "table", "schema"), strict=True))
            for name, text in texts.items():
                (root / name).write_text(text % f"{kinds[name]}/v1")
            # What a repository already names stays.
            for _ in range(2):
                manifests.name_schemas(root)
                for name, text in texts.items():
                    self.assertEqual((root / name).read_text(), text % f"v2/{kinds[name]}")

    def test_translated_keywords_alone_describe_nothing(self):
        entry = {"fdl:translations": {"en": {"keywords": ["sales"]}}}
        self.assertEqual(manifests.languages(SINCE, entry), set())


if __name__ == "__main__":
    unittest.main()
