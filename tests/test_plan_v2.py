"""Read-only descriptor planning, without network access."""

import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import plan_v2 as planner  # noqa: E402


COMMIT = "019b57a1-0000-7000-8000-000000000001"
ROOT = planner.ROOT + "towns/"
INDEX = ROOT + "datapackage.json"


def fixture(old=False, **kwargs):
    doc = {
        "$schema": planner.OLD if old else planner.SCHEMA,
        "name": "towns",
        "fdl:id" if old else "id": "towns-id",
        "fdl:commit": COMMIT,
        "resources": [{"type": "table", "fdl:files": [{"deletes": ["deleted.parquet"]}]}],
        **kwargs,
    }
    raw = json.dumps(doc).encode()
    path = planner.manifests.paths(COMMIT)[int(old)]
    entry = {
        "path": path,
        "fdl:commit": COMMIT,
        "fdl:version": "1.10.0",
        "hash": "sha256:" + hashlib.sha256(raw).hexdigest(),
    }
    items = [
        entry | {"fdl:version": "2.0.0", "fdl:expired": "2026-01-01"},
        entry | {"fdl:version": "1.9.0", "path": "older"},
        entry,
        entry | {"fdl:version": "3.0.0", "fdl:withdrawn": True},
    ]
    return {INDEX: json.dumps({"id": "towns-id", "resources": items}).encode(), ROOT + path: raw}


class TestPlanner(unittest.TestCase):
    def test_latest_active(self):
        for old in [True, False]:
            row = planner.inspect("towns", fixture(old).__getitem__)
            self.assertEqual(row["version"], "1.10.0")
            self.assertEqual(row["upgrade"], old)
            self.assertEqual(row["tables_with_delete_sources"], 1)

    def test_current_snapshot_only_and_mixed_tables(self):
        data = fixture(resources=[
            {"type": "table", "name": "main.empty"},
            {"type": "table", "name": "main.live"},
            {"type": "table", "name": "main.old", "fdl:files": [{"deletes": {"rows": 1}}]},
            {"type": "file", "path": "assets/guide"},
        ])
        base = ROOT + f"rest/{COMMIT}/v1/namespaces/main/tables/"
        totals = {"total-delete-files": "1", "total-position-deletes": "2"}
        for table, active in [("empty", False), ("live", True)]:
            location = ROOT + f"catalog/{COMMIT}/main.{table}"
            metadata = {
                "location": location,
                "current-snapshot-id": 2,
                "snapshots": [
                    {"snapshot-id": 1, "summary": totals},
                    {"snapshot-id": 2, "summary": totals if active else {}},
                ],
                "properties": {"fdl.delete-source.a": "{}"} if active else {},
            }
            response = {"metadata": metadata, "metadata-location": location + "/metadata/v1.metadata.json"}
            data[base + table] = json.dumps(response).encode()
        self.assertEqual(planner.inspect("towns", data.get)["tables_with_delete_sources"], 2)
        metadata["properties"] = {}
        data[base + "live"] = json.dumps(response).encode()
        with self.assertRaisesRegex(ValueError, "Inconsistent"):
            planner.inspect("towns", data.get)
        del data[base + "live"]
        with self.assertRaisesRegex(ValueError, "Missing"):
            planner.inspect("towns", data.get)

    def test_unrelated_snapshot_cannot_count_as_no_deletes(self):
        data = fixture(resources=[{"type": "table", "name": "main.live"}])
        key = ROOT + f"rest/{COMMIT}/v1/namespaces/main/tables/live"
        location = ROOT + f"catalog/{COMMIT}/main.live"
        metadata = {"current-snapshot-id": 1, "snapshots": [{"snapshot-id": 1, "summary": {}}]}
        for other in (location.replace(COMMIT, "other"), location + "2", location.replace("towns", "other")):
            for table, path in [(other, location), (location, other), (other, other)]:
                data[key] = json.dumps({
                    "metadata": metadata | {"location": table},
                    "metadata-location": path + "/metadata/v1.metadata.json",
                }).encode()
                with self.assertRaisesRegex(ValueError, "Iceberg location"):
                    planner.inspect("towns", data.get)

    def test_invalid_table_name_never_fetched(self):
        data = fixture(resources=[{"type": "table", "name": "main../other"}])
        with self.assertRaisesRegex(ValueError, "table name"):
            planner.inspect("towns", data.__getitem__)

    def test_modern_path_alone_is_not_enough(self):
        data = fixture(**{"$schema": planner.OLD})
        self.assertTrue(planner.inspect("towns", data.__getitem__)["upgrade"])

    def test_rejects_untrusted_paths_before_get(self):
        with self.assertRaisesRegex(ValueError, "name"):
            planner.inspect("../towns", self.fail)
        data = fixture()
        index = json.loads(data[INDEX])
        index["resources"][2]["path"] = "https://example.org/manifest.json"
        data[INDEX] = json.dumps(index).encode()
        with self.assertRaisesRegex(ValueError, "path"):
            planner.inspect("towns", data.__getitem__)

    def test_checks_hash_and_identity(self):
        data = fixture()
        data[ROOT + planner.manifests.paths(COMMIT)[0]] += b" "
        with self.assertRaisesRegex(ValueError, "hash"):
            planner.inspect("towns", data.__getitem__)
        with self.assertRaisesRegex(ValueError, "id mismatch"):
            planner.inspect("towns", fixture(id="wrong").__getitem__)

    def test_references_do_not_trigger_requests(self):
        data = fixture(True, **{
            "fdl:upstreams": [{"url": planner.ROOT + "areas/"}],
            "fdl:definitions": [{"url": planner.ROOT + "codes"}],
            "fdl:dependencies": [{"url": "https://example.org/a", "name": "a"}],
        })
        row = planner.inspect("towns", data.__getitem__)
        self.assertEqual(planner.plan({"towns": row})["blocked"], {"towns": ["areas", "codes", "external:a"]})

    def test_order_and_cycles(self):
        def old(*refs):
            return {"upgrade": True, "external": [], "upstreams": refs}

        report = planner.plan({
            "one": old("current"), "two": old("one"), "current": {"upgrade": False},
            "x": old("y"), "y": old("x"), "z": old("missing"), "missing": {"error": "HTTP 404"},
        })
        self.assertEqual(report["batches"], [["one"], ["two"]])
        self.assertEqual(report["blocked"], {"x": ["y"], "y": ["x"], "z": ["missing"]})

    @patch("builtins.print")
    @patch("sys.argv", ["plan_v2.py", "towns"])
    def test_exit_codes(self, _):
        for data, expected in [(fixture(), 0), (fixture(True), 1), ({}, 2)]:
            with patch.object(planner, "read", data.__getitem__):
                self.assertEqual(planner.main(), expected)
