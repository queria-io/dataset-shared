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

    def pin(self, package, candidates, unreadable=()):
        """What each run of `fdl pin` was asked for."""
        self.package.write_text(json.dumps(package))
        asked = []

        def run():
            names = json.loads(self.package.read_text()).get("fdl:upstreams") or {}
            asked.append(sorted(names))
            if names.keys() & set(unreadable):
                raise subprocess.CalledProcessError(1, "fdl")

        try:
            upstreams.pin(run, self.package, candidates)
        finally:
            self.assertEqual(json.loads(self.package.read_text()), package)
        return asked

    def test_datasets_that_others_cannot_read_are_left_out(self):
        self.assertEqual(self.pin({}, {}), [])
        self.assertEqual(self.pin({}, {"a": "x", "b": "y"}), [["a", "b"]])
        self.assertEqual(self.pin({}, {"a": "x", "b": "y"}, "b"), [["a", "b"], ["a"], ["b"], ["a"]])
        self.assertEqual(self.pin({"fdl:definitions": {"d": "z"}}, {}), [[]])

    def test_a_dataset_that_the_repository_names_must_be_readable(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.pin({"fdl:upstreams": {"a": "x"}}, {"b": "y"}, "a")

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
