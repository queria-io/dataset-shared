"""Verify the numbered steps with a local stand-in for build-fdl.sh."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
SYNC = yaml.safe_load((ROOT / ".github/workflows/sync.yml").read_text())
STEPS = SYNC["jobs"]["sync"]["steps"]
CITIES = [step for step in STEPS if step.get("name", "").startswith("Apply target ")]
PLAN = next(step for step in STEPS if step.get("id") == "cities")


class CityStepsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        scripts = self.root / "shared/scripts"
        scripts.mkdir(parents=True)
        shutil.copy(ROOT / "scripts/city_steps.py", scripts)
        self.output = self.root / "output"
        self.env = {
            "PATH": os.environ["PATH"],
            "GITHUB_WORKSPACE": str(self.root),
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_WORKFLOW_REF": "queria-io/dataset-municipalities/.github/workflows/sync.yml@refs/heads/main",
            "SUPPORTED": "true",
        }
        self.dirs = ["prefectures/pref_aa"] + [f"cities/city_{n}" for n in range(10)]
        for target in self.dirs:
            (self.root / target).mkdir(parents=True)

    def plan(self, directories):
        return subprocess.run(["bash", "-e", "-c", PLAN["run"]], cwd=self.root,
                              env={**self.env, "DIRECTORIES": directories}, capture_output=True)

    def test_plan(self):
        self.assertEqual(self.plan(" ".join(self.dirs[:10])).returncode, 0)
        self.assertEqual(self.output.read_text().splitlines(),
                         [f"target{i}={d}" for i, d in enumerate(self.dirs[:10], 1)])

    def test_invalid_group(self):
        (self.root / "cities/linked").symlink_to(self.root / self.dirs[1])
        for invalid in ["", " ".join(self.dirs), "cities/city_1 cities/city_1", "cities/../cities/city_1",
                        "cities/missing", "cities/linked", "themes/aa", "cities/city_0\nkey=value"]:
            self.assertNotEqual(self.plan(invalid).returncode, 0)
            self.assertFalse(self.output.exists() and self.output.read_text())
        self.env["GITHUB_WORKFLOW_REF"] = "other"
        self.assertNotEqual(self.plan(self.dirs[0]).returncode, 0)

    def test_exclusive_and_sequential(self):
        bulk = next(step for step in STEPS if step.get("name") == "Build and push")
        self.assertEqual(bulk["if"], "inputs.city_steps == false && steps.preflight.outputs.skip != 'true'")
        self.assertEqual(len(CITIES), 10)
        for index, step in enumerate(CITIES, 1):
            self.assertEqual(step["name"], f"Apply target {index}")
            self.assertEqual(step["working-directory"], "${{ steps.cities.outputs.target%d }}" % index)
            self.assertEqual(step["if"], "inputs.city_steps && !cancelled() && steps.cities.outcome == 'success' && "
                             f"steps.cities.outputs.target{index} != '' && env.CITY_SUPERSEDED != '1'")
            self.assertEqual(step["run"], CITIES[0]["run"])
            self.assertEqual(step["env"], CITIES[0]["env"])
            self.assertNotIn("continue-on-error", step)

    def test_failure_and_supersession(self):
        standin = self.root / "shared/scripts/build-fdl.sh"
        standin.write_text('#!/bin/bash\nif [ "$1" != "" ]; then exit 9; fi\n'
                           'case "$PWD" in */city_0) exit 7;; */city_1) echo newer > "$FDL_SUPERSEDED_MARKER";; esac\n')
        standin.chmod(0o755)
        updates = self.root / "env"
        env = {**self.env, "FDL_SUPERSEDED_MARKER": str(self.root / "marker"), "GITHUB_ENV": str(updates)}
        for i, status in enumerate((0, 7, 0)):
            result = subprocess.run(["bash", "-e", "-c", CITIES[i]["run"]], cwd=self.root / self.dirs[i], env=env)
            self.assertEqual(result.returncode, status)
            self.assertEqual(updates.exists(), i == 2)
        self.assertEqual(updates.read_text(), "CITY_SUPERSEDED=1\n")
