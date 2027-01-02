"""A mixed Sync batch must not pass one city's identity to its neighbours."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import migrated_targets as targets

ONE = "01912345-6789-7890-aaaa-012345678901"
TWO = "01912345-6789-7890-aaaa-012345678902"
POLICY = {"migration": "0.56.0", "python_wheels": {"0.56.0": "f" * 64}}


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = self.root / ".github/fdl-migrations.json"
        self.config.parent.mkdir()
        self.config.write_text(json.dumps({"cities/a": ONE}))
        self.a, self.b = [self.root / "cities" / name for name in ("a", "b")]
        for d, uid in [(self.a, ONE), (self.b, TWO)]:
            d.mkdir(parents=True)
            (d / "datapackage.json").write_text(json.dumps({"name": d.name, "fdl:id": uid}))

    def test_install_only_when_needed_and_only_with_a_pinned_release(self):
        self.assertEqual(targets.plan(self.root, [self.b], {}), {})
        with self.assertRaisesRegex(ValueError, "released migration"):
            targets.plan(self.root, [self.a], {"python_wheels": {}})
        self.assertEqual(targets.plan(self.root, [self.b, self.a], POLICY),
                         {"version": "0.56.0", "sha256": "f" * 64})

    def test_root_and_working_directory(self):
        (self.root / "datapackage.json").write_text(json.dumps({"id": TWO}))
        self.config.write_text(json.dumps({".": TWO, "cities/a": ONE}))
        entries = targets.bindings(self.root)
        self.assertEqual(targets.select(self.root, self.root, entries), TWO)
        self.assertEqual(targets.select(self.root, self.a, entries), ONE)

    def test_bad_mapping_stops_before_any_build(self):
        for raw in ['{"cities/a":"%s","cities/a":"%s"}' % (ONE, TWO),
                    json.dumps({"cities/a": ONE, "cities/b": ONE}),
                    json.dumps({"../cities/a": ONE}), json.dumps({"cities/a": "test"}),
                    json.dumps({"cities/a": TWO}), json.dumps({"cities/b": ONE})]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.config.write_text(raw)
                targets.plan(self.root, [self.a, self.b], POLICY)

    def test_legacy_and_symlink(self):
        (self.a / "tabledoc.yml").touch()
        with self.assertRaisesRegex(ValueError, "native"):
            targets.plan(self.root, [self.a], POLICY)
        alias = self.root / "alias"
        alias.symlink_to(self.a)
        with self.assertRaisesRegex(ValueError, "real dataset"):
            targets.plan(self.root, [alias], POLICY)

    def test_group_keeps_the_original_writer_and_create_option_only_for_unmapped_directories(self):
        for name in ("build-fdl.sh", "migrated_targets.py", "manifests.py", "published_snapshot.py", "fdl_versions.py"):
            shutil.copy(SCRIPTS / name, self.root)
        build = self.root / "build-v2.sh"
        build.write_text('#!/bin/bash\necho "$FDL_V2|${FDL_MIGRATED_ID:-}|${FDL_CREATE:-}"\n')
        build.chmod(0o755)
        env = dict(PATH=os.environ["PATH"], GITHUB_WORKSPACE=str(self.root), FDL_MIGRATION_MAP="1",
                   FDL_MIGRATION_CLI="new", FDL_V2="original", FDL_CREATE="public")
        for d, expected in [(self.a, "new|" + ONE + "|"), (self.b, "original||public")]:
            self.assertEqual(subprocess.check_output(["bash", self.root / "build-fdl.sh"],
                                                     cwd=d, env=env, text=True).strip(), expected)
        for bad in ({"FDL_MIGRATED_ID": TWO}, {"FDL_MIGRATION_SHA256": "a" * 64}, {"FDL_MIGRATION_CLI": ""}):
            run = subprocess.run(["bash", self.root / "build-fdl.sh"], cwd=self.a,
                                 env=env | bad, capture_output=True)
            self.assertNotEqual(run.returncode, 0)
            self.assertFalse(run.stdout)

    def test_sync_never_passes_the_initial_digest(self):
        steps = yaml.safe_load((ROOT / ".github/workflows/sync.yml").read_text())["jobs"]["sync"]["steps"]
        ids = {step.get("id"): step for step in steps}
        self.assertIn("migrated_targets.py", ids["migrated"]["run"])
        self.assertIn("steps.migrated.outputs.version", ids["preflight"]["if"])
        self.assertEqual(ids["migration-cli"]["env"]["FDL_SHA256"], "${{ steps.migrated.outputs.sha256 }}")
        self.assertNotIn("FDL_MIGRATION_SHA256", ids["build"]["env"])
        self.assertIn("steps.migration-cli.outputs.path", ids["build"]["env"]["FDL_MIGRATION_CLI"])
