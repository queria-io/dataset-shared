"""Tests of upstreams.py: which other datasets a version names, and at which versions."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import upstreams  # noqa: E402

BASE = "https://data.queria.io/datasets/queria"
PROFILES = f"""
shop:
  target: dev
  outputs:
    dev:
      type: duckdb
      attach:
        - path: "ducklake:{{{{ env_var('FDL_WORKING') }}}}"
          alias: shop
        - path: "ducklake:{{{{ env_var('UPSTREAM_POI', '{BASE}/poi/metadata.db') }}}}"
          alias: poi
        - path: "ducklake:{BASE}/shop/metadata.db"
          alias: published
        - path: "https://example.com/other.db"
          alias: other
"""


class UpstreamsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.package = self.root / "datapackage.json"

    def test_other_datasets_on_queria_are_found(self):
        profiles = self.root / "profiles.yml"
        profiles.write_text(PROFILES)
        self.assertEqual(upstreams.attached(profiles, f"{BASE}/shop/"), {"poi": f"{BASE}/poi/"})
        self.assertEqual(upstreams.attached(self.root / "none.yml", ""), {})

    def test_the_path_may_use_environment_variables(self):
        profiles = self.root / "profiles.yml"
        attach = [
            {"path": f"ducklake:{{{{ env_var('UPSTREAM_CATALOGS', '{BASE}') }}}}/e_stat/metadata.db", "alias": "e_stat"},
            {"path": "ducklake:{{ env_var('UPSTREAM_CODH') }}", "alias": "codh"},
        ]
        profiles.write_text(json.dumps({"shop": {"outputs": {"dev": {"attach": attach}}}}))
        with patch.dict("os.environ", {"UPSTREAM_CODH": f"{BASE}/codh/versions/1/metadata.db"}):
            found = upstreams.attached(profiles, f"{BASE}/shop/")
        self.assertEqual(found, {"e_stat": f"{BASE}/e_stat/", "codh": f"{BASE}/codh/"})

    def pin(self, package, candidates, unreadable=(), lock=False):
        """What each run of `fdl pin` or `fdl lock` was asked for."""
        self.package.write_text(json.dumps(package))
        asked = []

        def run():
            names = json.loads(self.package.read_text()).get("fdl:dependencies" if lock else "fdl:upstreams") or {}
            asked.append(sorted(names))
            if names.keys() & set(unreadable):
                raise subprocess.CalledProcessError(1, "fdl")

        try:
            upstreams.pin(run, self.package, candidates, lock)
        finally:
            self.assertEqual(json.loads(self.package.read_text()), package)
        return asked

    def test_datasets_that_others_cannot_read_are_left_out(self):
        for lock in (False, True):
            self.assertEqual(self.pin({}, {}, lock=lock), [])
            self.assertEqual(self.pin({}, {"a": "x", "b": "y"}, lock=lock), [["a", "b"]])
            self.assertEqual(self.pin({}, {"a": "x", "b": "y"}, "b", lock), [["a", "b"], ["a"], ["b"], ["a"]])
            self.assertEqual(self.pin({"fdl:definitions": {"d": "z"}}, {}, lock=lock), [[]])

    def test_a_dataset_that_the_repository_names_must_be_readable(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.pin({"fdl:upstreams": {"a": "x"}}, {"b": "y"}, "a")
        with self.assertRaises(subprocess.CalledProcessError):
            self.pin({"fdl:dependencies": {"a": {"url": "x", "version": "^1"}}}, {"b": "y"}, "a", True)

    def test_the_names_have_the_form_that_fdl_reads(self):
        package = {"name": "shop", "fdl:definitions": {"d": "z"}}
        self.assertEqual(upstreams.named(package, {}, False), package)
        self.assertEqual(upstreams.named(package, {"a": "x"}, False), package | {"fdl:upstreams": {"a": "x"}})
        latest = {"fdl:definitions": {"d": {"url": "z", "version": "*"}}}
        self.assertEqual(upstreams.named(package, {}, True), package | latest)
        chosen = {"fdl:dependencies": {"b": {"url": "y", "version": "^1"}}}
        both = {"fdl:dependencies": {"a": {"url": "x", "version": "*"}} | chosen["fdl:dependencies"]}
        self.assertEqual(upstreams.named(package | chosen, {"a": "x"}, True), package | latest | both)

    def test_what_was_noted_is_found_in_the_file_of_either_fdl(self):
        (self.root / ".fdl").mkdir()
        old = {"a": {"url": "x"}, "fdl:definitions": {"d": {"url": "z"}}}
        (self.root / ".fdl/upstreams.json").write_text(json.dumps(old))
        self.assertEqual(upstreams.pinned(self.root), {"a": "x"})
        new = {"dependencies": {"b": {"url": "y"}}, "definitions": {"d": {"url": "z"}}}
        (self.root / "fdl-lock.json").write_text(json.dumps(new))
        self.assertEqual(upstreams.pinned(self.root), {"b": "y"})

    def test_unified_declarations(self):
        doc = {"fdl:definitions": {"terms": "https://example.org/v/"},
               "fdl:dependencies": {"data": "queria/calendar@^1"}}
        with patch.object(upstreams, "unified", return_value=True):
            new = upstreams.for_cli("fdl", doc, {})
            self.assertEqual(new, {"dependencies": {"terms": {"url": "https://example.org/v/", "version": "*"},
                                                      "data": "queria/calendar@^1"}})
            self.assertEqual(upstreams.for_cli("fdl", doc | new, {}), new)
            with self.assertRaisesRegex(ValueError, "Conflicting"):
                upstreams.for_cli("fdl", doc | {"dependencies": {"terms": "other/v@1"}}, {})
            self.package.write_text(json.dumps(new))
            noted = []
            upstreams.pin(lambda: noted.append(json.loads(self.package.read_text())), self.package,
                          {"data": "ignored", "extra": "url"}, True)
            self.assertEqual(noted, [{"dependencies": new["dependencies"] | {"extra": {"url": "url", "version": "*"}}}])
            self.assertEqual(json.loads(self.package.read_text()), new)
        with patch.object(upstreams, "unified", return_value=False):
            self.assertEqual(upstreams.for_cli("fdl", doc, {}), doc)
            with self.assertRaisesRegex(ValueError, "unified"):
                upstreams.for_cli("fdl", new, {})

    def test_capability(self):
        for binary, helps, expected in (("old", "fdl add --definitions", False), ("new", "fdl add", True)):
            with patch.object(upstreams.project_settings, "supports_config", return_value=True), \
                    patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, helps)):
                self.assertEqual(upstreams.unified(binary), expected)
        with patch.object(upstreams.project_settings, "supports_config", return_value=False):
            self.assertFalse(upstreams.unified("alpha"))

    def test_install_is_detected_by_frozen_support(self):
        for binary, code, help_text, expected in (
            ("legacy", 2, "", "lock"), ("other", 0, "install", "lock"),
            ("current", 0, "install --frozen", "install"),
        ):
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], code, help_text)):
                self.assertEqual(upstreams.install_command(binary), expected)
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "")):
            with self.assertRaises(subprocess.CalledProcessError):
                upstreams.install_command("broken")

    def test_the_alphas_have_no_lock(self):
        for version, lock in (("2.0.0-alpha.8", False), ("2.0.0-alpha.10", True), ("2.0.0-rc.1", True), ("2.1.0", True)):
            path = self.root / version
            path.write_text(f"#!/bin/sh\necho fdl {version}\n")
            path.chmod(0o755)
            self.assertEqual(upstreams.locks(str(path)), lock)

    def test_models_depend_on_the_tables_that_their_sql_reads(self):
        def model(sql, **more):
            return {"resource_type": "model", "compiled_code": sql, "depends_on": {"nodes": ["model.shop.a"]}, **more}

        manifest = {
            "nodes": {
                "x": model("WITH poi AS (FROM poi.places.poi) SELECT * FROM poi JOIN zip.main.codes USING (id)"),
                "python": model("import poi.places.poi", language="python"),
                "broken": model("SELEC 1"),
                "seed": {"resource_type": "seed"},
            }
        }
        found = {"poi": "u", "unused": "v"}
        upstreams.add_reads(manifest, found)
        upstreams.add_reads(manifest, found)
        self.assertEqual(manifest["nodes"]["x"]["depends_on"]["nodes"], ["model.shop.a", "poi.places.poi"])
        self.assertEqual(manifest["nodes"]["python"]["depends_on"]["nodes"], ["model.shop.a"])
        self.assertEqual(upstreams.declare(manifest, found), {"poi": "u"})
        source = manifest["sources"]["poi.places.poi"]
        self.assertEqual((source["database"], source["schema"], source["identifier"]), ("poi", "places", "poi"))


if __name__ == "__main__":
    unittest.main()
