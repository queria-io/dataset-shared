"""What compare_v2 calls a difference between v1 and v2."""

import hashlib
import json
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import compare_v2

TABLE = {"rows": 2, "columns": [("id", "INTEGER")], "files": [("a.parquet", 10)]}


class LatestManifestTest(unittest.TestCase):
    def setUp(self):
        self.root = "https://example.org/demo"
        self.commit = "01912345-6789-7890-aaaa-0123456789ab"
        self.doc = {"name": "demo", "fdl:commit": self.commit, "resources": []}

    def load(self, old=False, inactive=False, tamper=False, named=False):
        raw = json.dumps(self.doc | {"fdl:id" if old else "id": "abc"}).encode()
        path = compare_v2.paths(self.commit)[old]
        active = {"fdl:commit": self.commit, "path": path, "fdl:version": "1.10.0",
                  "hash": "sha256:" + hashlib.sha256(raw).hexdigest()}
        entries = [{"fdl:version": "2.0.0", "fdl:expired": "2026-01-01T00:00:00Z"},
                   {"fdl:version": "3.0.0", "fdl:withdrawn": "cancelled"}]
        if not inactive:
            entries.extend([{"fdl:version": "1.9.0"}, active])
        if named:
            entries = [entry for entry in entries if "fdl:withdrawn" not in entry]
            for entry in entries:
                entry["name"] = entry.pop("fdl:version")
        index = {"name": "demo", "resources": entries}
        if not old:
            index["id"] = "abc"
        files = {self.root + "/datapackage.json": json.dumps(index).encode(),
                 self.root + "/" + path: raw + (b" " if tamper else b"")}
        return compare_v2.latest_manifest(self.root, files.__getitem__)

    def test_highest_active_and_exact_hash_for_both_paths(self):
        for old in (True, False):
            self.assertEqual(self.load(old)[0]["fdl:version"], "1.10.0")
            with self.assertRaisesRegex(ValueError, "hash"):
                self.load(old, tamper=True)

    def test_named_resources(self):
        self.assertEqual(self.load(named=True)[0]["name"], "1.10.0")

    def test_pinned_rest_does_not_require_the_legacy_alias(self):
        entry, manifest = self.load(named=True)
        with (
            patch.object(compare_v2, "latest_manifest", return_value=(entry, manifest)),
            patch.object(compare_v2, "get", side_effect=AssertionError("unexpected alias lookup")),
            patch.object(compare_v2, "connect") as connect,
            patch.object(compare_v2, "tables", return_value={}),
        ):
            self.assertEqual(compare_v2.v2(self.root), (f"1.10.0 {self.commit}", {}))
            query = connect.return_value.__enter__.return_value.execute.call_args.args[0]
            self.assertIn(f"ENDPOINT '{self.root}/rest/{self.commit}'", query)

    def test_legacy_rest_alias_must_match_the_selected_release(self):
        entry, manifest = self.load()
        with (
            patch.object(compare_v2, "latest_manifest", return_value=(entry, manifest)),
            patch.object(compare_v2, "get", return_value=b'{"overrides":{"prefix":"stale"}}') as get,
            self.assertRaisesRegex(ValueError, "/rest serves stale"),
        ):
            compare_v2.v2(self.root)
        get.assert_called_once_with(self.root + "/rest/v1/config")

    def test_no_active_version(self):
        with self.assertRaisesRegex(ValueError, "No active"):
            self.load(inactive=True)

    def test_manifest_must_match_index_and_be_active(self):
        doc = self.doc
        for key in ("fdl:commit", "fdl:withdrawn", "fdl:expired", "name"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Unexpected manifest"):
                self.doc = doc | {key: "other"}
                self.load()


class DifferencesTest(unittest.TestCase):
    def found(self, new):
        return list(compare_v2.differences({"main.t": TABLE}, new))

    def test_the_same(self):
        self.assertEqual(self.found({"main.t": dict(TABLE)}), [])

    def test_each_kind(self):
        self.assertEqual(self.found({}), ["main.t: only in v1"])
        self.assertEqual(self.found({"main.t": TABLE | {"rows": 1}}), ["main.t: 2 rows in v1, 1 in v2"])
        self.assertIn("1 columns differ", self.found({"main.t": TABLE | {"columns": []}})[0])
        self.assertIn("2 files differ", self.found({"main.t": TABLE | {"files": [("a.parquet", 11)]}})[0])

    def test_types_that_iceberg_lacks(self):
        kinds = {"TINYINT": "INTEGER", "JSON": "VARCHAR"}
        kinds |= {"STRUCT(a USMALLINT, b DATE)[]": "STRUCT(a INTEGER, b DATE)[]"}
        kinds |= {k: "GEOMETRY('OGC:CRS84')" for k in ("GEOMETRY", "GEOMETRY('OGC:CRS84')")}
        kinds |= {"GEOMETRY('EPSG:6677')": "GEOMETRY('EPSG:6677')"}
        self.assertEqual({k: compare_v2.in_iceberg(k) for k in kinds}, kinds)


class DuckLakeTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.con = self.enterContext(compare_v2.duckdb.connect())
        self.con.execute("INSTALL ducklake; LOAD ducklake")
        self.con.execute(f"ATTACH 'ducklake:{folder}/c.db' AS l (DATA_PATH '{folder}/d', DATA_INLINING_ROW_LIMIT 5)")
        self.con.execute("CREATE TABLE l.t AS SELECT range AS id FROM range(1000)")

    def test_a_view_is_a_difference(self):
        before = compare_v2.tables(self.con, "l")
        self.con.execute("CREATE VIEW l.v AS SELECT id FROM l.t")
        after = compare_v2.tables(self.con, "l")
        for found in (before, after):
            found["main.t"]["files"] = []
        self.assertEqual(list(compare_v2.differences(after, before)), ["main.v: only in v1"])

    def test_only_hidden_views_are_left_out(self):
        self.con.execute("CREATE VIEW l.staged AS FROM l.t; CREATE VIEW l.shown AS FROM l.t")
        self.assertEqual(compare_v2.distributed(self.con, "l").keys(), {"main.t", "main.staged", "main.shown"})
        self.con.execute("CREATE SCHEMA l._tabledoc")
        self.con.execute(
            """CREATE TABLE l._tabledoc.tables AS FROM (VALUES ('main', 'staged', true), ('main', 't', true),
            ('main', 'shown', false)) x(schema_name, table_name, hidden)"""
        )
        self.assertEqual(compare_v2.distributed(self.con, "l").keys(), {"main.t", "main.shown"})

    def test_rows_in_the_catalog_are_found(self):
        self.assertEqual(compare_v2.inlined(self.con, "l"), set())
        self.con.execute("CREATE TABLE l.deleted AS SELECT range AS id FROM range(1000)")
        self.con.execute("DELETE FROM l.deleted WHERE id = 5")
        self.con.execute("INSERT INTO l.t VALUES (-1)")
        self.assertEqual(compare_v2.inlined(self.con, "l"), {"main.t", "main.deleted"})


if __name__ == "__main__":
    unittest.main()
