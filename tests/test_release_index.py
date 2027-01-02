"""A new series shares the original URL without changing any existing releases."""

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import compare_v2
import dbt_select
import pinned_inputs
import project_catalog
import publish_v2
import release_index

ID = "01912345-6789-7890-aaaa-0123456789ab"


def release(index, version, legacy=False, **extra):
    commit = f"01912345-6789-7890-aaaa-0123456789{index:02d}"
    raw = json.dumps({"name": "demo", "id": ID, "fdl:commit": commit, "resources": []}).encode()
    row = {"name": version, "fdl:commit": commit, "hash": "sha256:" + hashlib.sha256(raw).hexdigest(),
           "path": f"datapackage-{commit}.json", **extra}
    if legacy:
        row["fdl:version"] = version
        if index == 1:
            row["path"] = f"commits/{commit}.json"
    return row, raw


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.first, _ = release(1, "1.0.0", True)
        self.old, self.old_raw = release(2, "1.2.1", True)
        self.current, self.raw = release(3, "2.0.0")
        self.rows = [self.first, self.old, self.current]
        self.listing = {"name": "demo", "id": ID, "resources": self.rows,
                        "profile": "data-package-catalog", "$schema": "https://fdl.queria.io/schemas/v2/catalog.json"}

    def test_same_url_retains_pins_and_selects_the_new_major(self):
        raw = json.dumps(self.listing).encode()
        self.assertTrue(release_index.validate_history(self.listing))
        self.assertEqual(json.dumps(self.listing).encode(), raw)
        self.assertEqual(pinned_inputs.choose("demo", raw)["version"], "2.0.0")
        for previous in self.rows[:2]:
            selected = pinned_inputs.choose("demo", raw, previous["fdl:commit"])
            self.assertEqual(selected["version"], previous["fdl:version"])
            self.assertEqual(selected["path"], previous["path"])
            self.assertEqual(selected["hash"], previous["hash"])
        files = {"datapackage.json": raw, self.current["path"]: self.raw}
        self.assertEqual(publish_v2.latest_entry("demo", files.get), self.current)
        self.assertIsNone(dbt_select.verified_commit("demo", files.__getitem__))
        selected, doc = compare_v2.latest_manifest("demo", lambda key: files[key.removeprefix("demo/")])
        self.assertEqual(selected, self.current)
        self.assertEqual(doc["id"], ID)
        with self.assertRaisesRegex(ValueError, "pinned Iceberg"):
            next(project_catalog.catalogs("demo", read=files.__getitem__))
        files[self.current["path"]] += b" "
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            compare_v2.latest_manifest("demo", lambda key: files[key.removeprefix("demo/")])

    def test_expired_major_still_reserves_its_number(self):
        expired, _ = release(4, "4.9.0", True, **{"fdl:expired": "2027-01-01T00:00:00Z"})
        new, _ = release(5, "5.0.0")
        history = self.listing | {"resources": [expired, self.first, self.old, new]}
        self.assertTrue(release_index.validate_history(history))
        self.assertEqual(pinned_inputs.choose("demo", json.dumps(history))["version"], "5.0.0")
        with self.assertRaises(ValueError):
            pinned_inputs.choose("demo", json.dumps(history), expired["fdl:commit"])

    def test_invalid_identity_or_status_cannot_revive_a_version(self):
        conflict = self.old | {"fdl:withdrawn": "removed", "fdl:expired": "2027-01-01T00:00:00Z"}
        with self.assertRaisesRegex(ValueError, "both withdrawn and expired"):
            release_index.validate_history(self.listing | {"resources": [conflict, self.current]})
        for value in ("", "demo", None, 11):
            with self.subTest(value=value), self.assertRaises(ValueError):
                release_index.validate_history(self.listing | {"id": value})
        for marker in ("fdl:expired", "fdl:withdrawn", "fdl:expiring"):
            for value in (False, "", None, 1):
                history = self.listing | {"resources": [self.old | {marker: value}, self.current]}
                with self.subTest(marker=marker, value=value), self.assertRaises(ValueError):
                    pinned_inputs.choose("demo", json.dumps(history), self.old["fdl:commit"])
        for marker, value in (("fdl:withdrawn", "removed"), ("fdl:expired", "2027-01-01T00:00:00Z")):
            history = self.listing | {"resources": [self.old | {marker: value}, self.current]}
            with self.subTest(marker=marker), self.assertRaises(ValueError):
                pinned_inputs.choose("demo", json.dumps(history), self.old["fdl:commit"])
            self.assertEqual(pinned_inputs.choose("demo", json.dumps(history))["version"], "2.0.0")

    def test_mixed_index_contract_even_for_old_pins(self):
        for key in ("profile", "$schema", "name"):
            missing = self.listing.copy()
            del missing[key]
            for invalid in (missing, self.listing | {key: ""}):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    release_index.validate_history(invalid)
        self.current["fdl:published"] = "2027-02-28T00:00:00Z"
        self.assertTrue(release_index.validate_history(self.listing))
        for value in (None, False, "2027-02-29T00:00:00Z", "2027-01-01", "2027-01-01T25:00:00Z"):
            self.current["fdl:published"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                pinned_inputs.choose("demo", json.dumps(self.listing), self.old["fdl:commit"])

    def test_invalid_transition_not_hidden_by_pin(self):
        later, _ = release(4, "2.1.1")
        previous, _ = release(5, "2.0.1")
        for rows in (
            [self.old, self.first, self.current, later, previous],
            [self.old, self.current, self.first],
            [self.first, self.old, later],
            [self.old, self.current | {"name": "3.0.0"}],
            [self.old, self.current | {"name": "1.3.0"}],
            [self.old, self.current | {"name": "2.00.0"}],
            [self.old, self.current | {"path": "commits/" + self.current["fdl:commit"] + ".json"}],
            [self.old, self.current | {"fdl:commit": self.old["fdl:commit"]}],
            [self.old, self.current | {"fdl:withdrawn": True}],
            [self.old, self.current | {"fdl:catalog": "catalog/"}],
            [self.old | {"fdl:catalog": "catalog/"}, self.current],
            [self.old | {"fdl:published": False}, self.current],
            [self.old | {"fdl:expiring": True}, self.current],
            [self.old, self.current | {"hash": "bad"}],
            [self.old | {"name": "1.2.2"}, self.current],
            [*self.rows, later, later],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                pinned_inputs.choose("demo", json.dumps(self.listing | {"resources": rows}), self.old["fdl:commit"])

    def test_unsupported_writers_stop_before_restoring_the_parent(self):
        files = {"datapackage.json": json.dumps(self.listing).encode()}
        for detached in (False, True):
            with tempfile.TemporaryDirectory() as root:
                with self.assertRaisesRegex(ValueError, "Cannot write mixed history"):
                    publish_v2.restore_latest(Path(root), "demo", files.__getitem__, detached=detached)
                self.assertEqual(list(Path(root).iterdir()), [])
