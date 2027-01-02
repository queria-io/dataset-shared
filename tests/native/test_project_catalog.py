import hashlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from project_catalog import catalogs


class CatalogTests(unittest.TestCase):
    def test_does_not_read_writer_only_recovery_for_an_iceberg_input(self):
        commit = "01912345-6789-7890-aaaa-012345678901"
        path = f"datapackage-{commit}.json"
        raw = json.dumps({"name": "example", "fdl:commit": commit}).encode()
        item = {"name": "1.0.0", "fdl:commit": commit, "path": path,
                "hash": "sha256:" + hashlib.sha256(raw).hexdigest()}
        files = {"datapackage.json": json.dumps({"name": "example", "resources": [item]}).encode(), path: raw}
        with self.assertRaisesRegex(ValueError, "pinned Iceberg"):
            next(catalogs("example", read=files.__getitem__))

    def test_old_and_new_paths_are_pinned_and_verified(self):
        base = "https://data.queria.io/datasets/queria/example/"
        entries = []
        files = {}
        expected = []
        for i in range(1, 4):
            commit = f"01912345-6789-7890-aaaa-01234567890{i}"
            path = f"commits/{commit}.json" if i == 1 else f"datapackage-{commit}.json"
            catalog = {"dataPath": base + "tables/", "path": f"commits/{commit}.db"}
            raw = json.dumps({"name": "example", "fdl:commit": commit, "fdl:ducklakeCatalog": catalog}).encode()
            files[path] = raw
            entries.append({"fdl:version": f"1.0.{i}", "fdl:commit": commit, "path": path,
                            **({"fdl:expired": "2027-01-01T00:00:00Z"} if i == 3 else {}), "hash": "sha256:" + hashlib.sha256(raw).hexdigest()})
            expected.append((base + catalog["path"], catalog["dataPath"]))
        files["datapackage.json"] = json.dumps({"name": "example", "resources": entries}).encode()
        self.assertEqual(list(catalogs("example", read=files.get)), [expected[1], expected[0]])
        files[entries[1]["path"]] += b" "
        with self.assertRaisesRegex(ValueError, "checksum"):
            next(catalogs("example", read=files.get))
