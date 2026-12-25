"""Check that only the opt-in EDINET workflow can publish a recovery ZIP."""

import unittest
from pathlib import Path

import yaml


class RecoveryTest(unittest.TestCase):
    def test_scoped_failure_upload(self):
        path = Path(__file__).resolve().parents[1] / ".github/workflows/sync.yml"
        workflow = yaml.safe_load(path.read_text())
        self.assertFalse(workflow[True]["workflow_call"]["inputs"]["edinet_recovery"]["default"])
        steps = workflow["jobs"]["sync"]["steps"]
        names = [step.get("name") for step in steps]
        fetch = names.index("Fetch recovery artifacts")
        build = names.index("Build and push")
        upload = names.index("Preserve failed ZIP")
        self.assertLess(fetch, build)
        self.assertLess(build, upload)
        for step in (steps[fetch], steps[upload]):
            self.assertIn("inputs.edinet_recovery", step["if"])
            self.assertIn("github.repository == 'queria-io/dataset-edinet'", step["if"])
            self.assertIn("github.ref == 'refs/heads/main'", step["if"])
        self.assertIn("failure()", steps[upload]["if"])
        self.assertIn("env.EDINET_ZIP_PENDING == '1'", steps[upload]["if"])
        self.assertEqual(steps[upload]["with"]["retention-days"], 3)
        self.assertEqual(steps[upload]["with"]["path"], "${{ runner.temp }}/edinet-recovery/outgoing/")
