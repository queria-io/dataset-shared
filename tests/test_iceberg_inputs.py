"""Public, commit-pinned inputs in a temporary dbt profile."""
from contextlib import chdir
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import declared_inputs
import pinned_inputs as pins
import upstreams

PUBLIC_FETCH = pins.fetch
ID = "01912345-6789-7890-aaaa-012345678901"
OLD = "01912345-6789-7890-aaaa-012345678902"
NEW = "01912345-6789-7890-aaaa-012345678903"
URL = pins.BASE + "demo/"
ENDPOINT = URL + "rest/" + NEW
CONFIG = f"rest/{NEW}/v1/config"


class IcebergInputs(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.enterContext(patch.dict(os.environ, FDL_ICEBERG_INPUTS="1", FDL_SELECTED_INPUTS="", FDL_SOURCE="stage"))
        Path("stage").mkdir()
        Path("scripts").mkdir()
        Path("scripts/inputs.json").write_text('{"version":1,"git":true,"https":[]}')
        self.declare("*")
        self.profile = Path("profiles.yml")
        self.attach = {"alias": "demo", "read_only": True, "is_ducklake": True,
                       "path": "ducklake:{{ env_var('UPSTREAM_CATALOGS', '" + pins.BASE.rstrip("/") + "') }}/demo/metadata.db"}
        self.working = {"alias": "working", "path": "ducklake:{{ env_var('FDL_WORKING') }}"}
        self.profile.write_bytes(self.profile_bytes([self.working, self.attach]))
        self.manifest = json.dumps({"name": "demo", "fdl:commit": NEW, "id": ID,
                                    "resources": [{"name": "main.numbers", "type": "table"}]}).encode()
        self.old = {"fdl:version": "1.2.1", "fdl:commit": OLD, "path": f"commits/{OLD}.json",
                    "hash": "sha256:" + "a" * 64}
        self.new = {"name": "2.0.0", "fdl:commit": NEW, "path": f"datapackage-{NEW}.json",
                    "hash": pins.digest(self.manifest)}
        self.index = {"name": "demo", "id": ID, "resources": [self.old, self.new],
                      "$schema": "https://fdl.queria.io/schemas/v2/catalog.json", "profile": "data-package-catalog"}
        self.config = {"defaults": {}, "overrides": {}}
        self.entry = {"url": URL, "requested": {"url": URL, "version": "=2.0.0"},
                      "version": "2.0.0", "id": ID, "hash": self.new["hash"], "commit": NEW}
        self.write_lock()
        self.fetch = self.enterContext(patch.object(pins, "fetch", side_effect=self.read))

    def read(self, name, key, *_):
        self.assertEqual(name, "demo")
        return {"datapackage.json": json.dumps(self.index).encode(), self.new["path"]: self.manifest,
                CONFIG: json.dumps(self.config).encode()}[key]

    def write_lock(self, **changes):
        Path("stage/fdl-lock.json").write_text(json.dumps({
            "lockfileVersion": 2, "dependencies": {"demo": self.entry | changes}}))

    def declare(self, version):
        Path("datapackage.json").write_text(json.dumps({"dependencies": {"demo": "queria/demo@" + version}}))

    def profile_bytes(self, attach):
        return json.dumps({"consumer": {"outputs": {"dev": {"type": "duckdb", "attach": attach}}}}).encode()

    def test_preflight_lock_materialize_and_publish(self):
        original = self.profile.read_bytes()
        selected = {}
        declared_inputs.external(selected)
        os.environ["FDL_SELECTED_INPUTS"] = json.dumps(selected)
        pins.prepare()
        package = pins.for_build(json.loads(Path("datapackage.json").read_text()))
        self.assertEqual(package["fdl:dependencies"]["demo"], self.entry["requested"])
        pins.materialize()
        pins.check_lock(Path("stage"), materialized=True)
        self.assertEqual(self.profile.read_bytes(), original)
        self.assertFalse((pins.folder() / "demo/metadata.db").exists())
        self.assertEqual((pins.folder() / "demo/datapackage.json").read_bytes(), self.manifest)
        profile = pins.folder() / "dbt/profiles.yml"
        self.assertEqual(upstreams.attached(profile, ""), {"demo": URL})
        output = yaml.safe_load(profile.read_bytes())["consumer"]["outputs"]["dev"]
        self.assertEqual(output["extensions"], ["httpfs", "iceberg"])
        working, ice = output["attach"]
        self.assertEqual(working, self.working)
        self.assertTrue(ice["read_only"])
        self.assertEqual(ice["type"], "iceberg")
        self.assertEqual(ice["options"], {"URI": ENDPOINT, "AUTHORIZATION_TYPE": "none",
                                          "ACCESS_DELEGATION_MODE": "none"})
        profile.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "profile changed"):
            pins.check_lock(Path("stage"), materialized=True)

    def test_exact_version_and_expiration_never_fall_back(self):
        self.declare("1.2.1")
        self.assertEqual(pins.resolve(1)["demo"]["commit"], OLD)
        self.declare("=2.0.0")
        self.assertEqual(pins.resolve(1)["demo"]["commit"], NEW)
        pins.prepare()
        self.new["fdl:expired"] = "2027-01-01T00:00:00Z"
        for action in (lambda: pins.resolve(1), pins.materialize):
            with self.assertRaisesRegex(ValueError, "no active release"):
                action()
        self.assertFalse((pins.folder() / "dbt").exists())

    def test_explicit_iceberg_on_a_legacy_pin_requires_a_catalog(self):
        raw = json.dumps(self.index)
        self.assertNotIn("iceberg", pins.build_input("demo", raw, OLD))
        with patch.dict(os.environ, FDL_ICEBERG_INPUTS="all"):
            with self.assertRaisesRegex(ValueError, "does not advertise"):
                pins.build_input("demo", raw, OLD)
            self.old["fdl:catalog"] = f"catalog/{OLD}/"
            item = pins.build_input("demo", json.dumps(self.index), OLD)
            self.assertTrue(item["iceberg"])
            self.assertEqual(item["path"], f"commits/{OLD}.json")
            self.assertEqual(item["version"], "1.2.1")

    def test_legacy_declarations_cannot_silently_revert_to_ducklake(self):
        Path("datapackage.json").write_text("{}")
        Path("scripts/inputs.json").write_text(json.dumps(
            {"version": 1, "git": True, "https": [], "upstreams": ["queria/demo"]}))
        with patch.dict(os.environ, FDL_ICEBERG_INPUTS="all"), self.assertRaisesRegex(ValueError, "dependencies"):
            pins.prepare()

    def test_newer_release_does_not_change_the_running_build(self):
        pins.prepare()
        newer = "01912345-6789-7890-aaaa-012345678905"
        self.index["resources"].append(self.new | {
            "name": "2.0.1", "fdl:commit": newer, "path": f"datapackage-{newer}.json"})
        pins.materialize()
        selected = pins.check_lock(Path("stage"), materialized=True)
        self.assertEqual(selected["demo"]["commit"], NEW)
        self.assertNotIn(newer, (pins.folder() / "dbt/profiles.yml").read_text())

    def test_changed_release_before_publish(self):
        pins.prepare()
        pins.materialize()
        self.new["fdl:expired"] = "2027-01-01T00:00:00Z"
        with self.assertRaisesRegex(ValueError, "no active release"):
            pins.check_lock(Path("stage"), materialized=True)

    def test_changed_pin_or_unavailable_catalog(self):
        pins.prepare()
        for changes in ({"requested": {"url": URL, "version": "*"}}, {"commit": OLD},
                        {"id": OLD}, {"url": "https://elsewhere.invalid/"}, {"hash": self.old["hash"]}):
            self.write_lock(**changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "lock mismatch"):
                pins.materialize()
        self.write_lock()
        self.config["overrides"] = {"uri": "https://elsewhere.invalid/"}
        with self.assertRaisesRegex(ValueError, "REST config"):
            pins.materialize()
        self.config["overrides"] = {}
        self.manifest += b" "
        with self.assertRaisesRegex(ValueError, "manifest mismatch"):
            pins.materialize()

    def test_public_only_and_no_redirects(self):
        def get(name, key, *args):
            if key == CONFIG:
                return PUBLIC_FETCH(name, key, *args)
            return self.read(name, key, *args)

        self.fetch.side_effect = get
        for status in (b"401", b"403", b"302", b"404"):
            with patch.object(pins.subprocess, "check_output", return_value=status) as curl:
                with self.subTest(status=status), self.assertRaisesRegex(ValueError, "cannot read dependency"):
                    pins.prepare()
                self.assertEqual(set(curl.call_args.kwargs["env"]), {"PATH"})
                command = curl.call_args.args[0]
                self.assertEqual(command[-1], ENDPOINT + "/v1/config")
                self.assertNotIn("--location", command)
                self.assertNotIn("--user", command)
        self.assertFalse(pins.folder().exists())

    def test_profile_requires_the_expected_read_only_input(self):
        for attach in ([], [self.attach] * 2, [self.attach | {"read_only": False}],
                       [self.attach | {"secret": "protected"}],
                       [self.attach | {"path": "ducklake:" + pins.BASE + "other/metadata.db"}]):
            self.profile.write_bytes(self.profile_bytes(attach))
            with self.subTest(attach=attach), self.assertRaises(ValueError):
                pins.dbt_profile({"demo": NEW})
