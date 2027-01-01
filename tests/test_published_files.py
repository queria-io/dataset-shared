"""The two descriptions of a table must report the same physical files."""

import hashlib
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastavro import writer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from published_files import data_files
import staging_full

COMMIT = "01912345-6789-7890-aaaa-0123456789ab"
BASE = "https://example.com/demo/"
TABLE = {"name": "main.example", "type": "table"}
REST = f"rest/{COMMIT}/v1/namespaces/main/tables/example"
META = f"catalog/{COMMIT}/main.example/metadata/"
PATH = "tables/example.parquet"
DIGEST = "sha256:" + "a" * 64
FILE = {"path": PATH, "rows": 3, "bytes": 100, "hash": DIGEST}


def record(name, **fields):
    return {"name": name, "type": "record", "fields": [{"name": k, "type": t} for k, t in fields.items()]}


def avro(schema, rows):
    buf = BytesIO()
    writer(buf, schema, rows)
    return buf.getvalue()


LIST = record("manifest", manifest_path="string", content="int")
ENTRY = record("entry", status="int", data_file=record(
    "file", content="int", file_path="string", record_count="long", file_size_in_bytes="long",
))


class FilesTest(unittest.TestCase):
    def setUp(self):
        self.snapshot = {
            "snapshot-id": 2,
            "manifest-list": BASE + META + "snapshot.avro",
            "summary": {"total-data-files": "1", "total-records": "3", "total-position-deletes": "1"},
        }
        self.metadata = {
            "location": BASE + META.removesuffix("/metadata/"),
            "current-snapshot-id": 2,
            "snapshots": [{"snapshot-id": 1}, self.snapshot],
            "properties": {"fdl.sha256." + hashlib.sha256(PATH.encode()).hexdigest(): DIGEST},
        }
        data = {"file_path": BASE + PATH, "content": 0, "record_count": 3, "file_size_in_bytes": 100}
        self.objects = {
            META + "snapshot.avro": avro(LIST, [
                {"content": 1, "manifest_path": BASE + META + "deletes.avro"},
                {"content": 0, "manifest_path": BASE + META + "data.avro"},
            ]),
            META + "data.avro": avro(ENTRY, [
                {"status": 2, "data_file": data | {"file_path": BASE + "tables/removed.parquet"}},
                {"status": 1, "data_file": data},
            ]),
        }

    def serialize_rest(self):
        self.objects[REST] = json.dumps({
            "metadata": self.metadata, "metadata-location": BASE + META + "v1.metadata.json",
        }).encode()

    def files(self):
        self.serialize_rest()
        return data_files(TABLE, COMMIT, BASE, self.objects.get)

    def test_delete_vectors_and_removed_files_are_not_data_files(self):
        self.assertEqual(self.files(), [FILE])
        old = FILE | {"deletes": {"path": "tables/removed-rows.parquet", "rows": 1}}
        self.assertEqual(data_files({"fdl:files": [old]}, COMMIT, BASE, None), [old])
        self.assertEqual(data_files({"fdl:files": []}, COMMIT, BASE, None), [])

    def stage(self, table):
        self.serialize_rest()
        path = f"datapackage-{COMMIT}.json"
        self.objects[path] = json.dumps({
            "name": "demo", "id": "test", "fdl:commit": COMMIT, "fdl:ducklakeCatalog": {"path": "db"},
            "resources": [table],
        }).encode()
        self.objects["datapackage.json"] = json.dumps({"name": "demo", "resources": [{
            "fdl:version": "1.0.0", "fdl:commit": COMMIT, "path": path,
            "hash": "sha256:" + hashlib.sha256(self.objects[path]).hexdigest(),
        }]}).encode()
        with tempfile.TemporaryDirectory() as tmp, patch.object(staging_full, "DATA", BASE.removesuffix("demo/")), \
                patch.dict(staging_full.TABLES, demo={TABLE["name"]}):
            store = Path(tmp).resolve()
            for key, data in self.objects.items():
                (store / key).parent.mkdir(parents=True, exist_ok=True)
                (store / key).write_bytes(data)
            self.assertEqual(staging_full.snapshot(store, "demo", "demo", "test", None),
                             (COMMIT, {TABLE["name"]: [str(store / PATH)]}))

    def test_staging_checks_parquet_with_and_without_inventory(self):
        self.snapshot["summary"].pop("total-position-deletes")
        self.objects[META + "snapshot.avro"] = avro(LIST, [{"content": 0, "manifest_path": BASE + META + "data.avro"}])
        self.objects[PATH] = b"x" * 100
        digest = "sha256:" + hashlib.sha256(self.objects[PATH]).hexdigest()
        legacy = TABLE | {"fdl:files": [FILE | {"hash": digest}]}
        with self.assertRaisesRegex(RuntimeError, "Iceberg checksum mismatch"):
            self.stage(legacy)
        self.metadata["properties"] = {}
        self.stage(legacy)
        with self.assertRaisesRegex(RuntimeError, "Iceberg and package disagree"):
            self.stage(TABLE | {"fdl:files": []})
        with self.assertRaisesRegex(RuntimeError, "Unexpected deletes"):
            self.stage(TABLE | {"fdl:files": [FILE | {"deletes": {"rows": 1}}]})
        with self.assertRaisesRegex(RuntimeError, "Bad Parquet"):
            self.stage(TABLE)
        self.metadata["properties"]["fdl.sha256." + hashlib.sha256(PATH.encode()).hexdigest()] = digest
        self.stage(TABLE)
        self.stage(legacy)
        self.objects[PATH] = b"y" * 100
        for table in (TABLE, legacy):
            with self.assertRaisesRegex(RuntimeError, "Bad Parquet"):
                self.stage(table)

    def test_staging_rejects_delete_manifests_even_without_summary(self):
        del self.snapshot["summary"]["total-position-deletes"]
        for table in (TABLE, TABLE | {"fdl:files": [FILE]}):
            with self.assertRaisesRegex(ValueError, "Unexpected deletes"):
                self.stage(table)
        self.objects[META + "snapshot.avro"] = avro(LIST, [])
        for key in ("total-position-deletes", "total-equality-deletes", "total-delete-files"):
            self.snapshot["summary"] = {key: "1"}
            with self.assertRaisesRegex(ValueError, "Unexpected deletes"):
                self.stage(TABLE)

    def test_missing_and_incomplete_snapshots_are_not_empty_tables(self):
        del self.objects[META + "data.avro"]
        with self.assertRaisesRegex(ValueError, "Missing manifest"):
            self.files()
        self.objects[META + "snapshot.avro"] = avro(LIST, [])
        with self.assertRaisesRegex(ValueError, "Incomplete snapshot"):
            self.files()
        self.snapshot["summary"] = {"total-data-files": "0", "total-records": "0"}
        self.assertEqual(self.files(), [])

    def test_rest_response_must_match_the_requested_table(self):
        self.metadata["location"] += "2"
        with self.assertRaisesRegex(ValueError, "Iceberg location"):
            self.files()
        self.metadata["location"] = self.metadata["location"][:-1]
        self.objects[REST] = json.dumps({
            "metadata": self.metadata, "metadata-location": BASE + META.replace(COMMIT, "other") + "v1.metadata.json",
        }).encode()
        with self.assertRaisesRegex(ValueError, "Iceberg location"):
            data_files(TABLE, COMMIT, BASE, self.objects.get)

    def test_manifest_must_belong_to_this_commit(self):
        for url in ("https://invalid.example/" + META + "x", BASE + "catalog/other/x", BASE + META + "../x"):
            self.snapshot["manifest-list"] = url
            with self.assertRaises(ValueError):
                self.files()
