"""complete_manifest of build-fdl.sh, with a stand-in for uv.

Run: python -m unittest discover -s tests
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[1] / "scripts/build-fdl.sh").read_text()
FUNCTION = re.search(r"^complete_manifest\(\) \{\n.*?^\}\n", SCRIPT, re.M | re.S)[0]
UV = f"""#!/bin/bash
[ "$2" = python ] && exec {sys.executable} "${{@:3}}"
echo "$3" >> calls
[ "$3" = deps ] && exit 0
echo "$3" > target/manifest.json
[ "$3" = parse ] || echo "$3" > target/run_results.json
exit "$STATUS"
"""


def model(code, materialized="table"):
    return {"resource_type": "model", "config": {"materialized": materialized}, "compiled_code": code}


def manifest(*nodes):
    return json.dumps({"nodes": dict(enumerate(nodes))})


PARTIAL = manifest(model("SELECT 1"), model(None))


class CompleteManifestTest(unittest.TestCase):
    def complete(self, before, status=0, project=True):
        """What dbt was called for, the manifest afterwards, and the finished process."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "target").mkdir()
        if project:
            (root / "dbt_project.yml").touch()
        path = root / "target/manifest.json"
        if before is not None:
            path.write_text(before)
            (root / "target/run_results.json").write_text("the build's")
        (root / "uv").write_text(UV)
        (root / "uv").chmod(0o755)
        env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}", "STATUS": str(status)}
        done = subprocess.run(
            ["bash", "-c", f"set -euo pipefail\n{FUNCTION}\ncomplete_manifest"],
            cwd=root, env=env, capture_output=True, text=True,
        )
        if before is not None:
            self.assertEqual((root / "target/run_results.json").read_text(), "the build's")
        calls = root / "calls"
        return (
            calls.read_text().split() if calls.exists() else [],
            path.read_text().strip() if path.exists() else None,
            done,
        )

    def test_a_build_of_some_models_compiles_every_model(self):
        calls, after, done = self.complete(PARTIAL)
        self.assertEqual((calls, after, done.returncode, done.stdout), (["compile"], "compile", 0, ""))

    def test_a_build_without_dbt_only_parses(self):
        calls, after, done = self.complete(None)
        self.assertEqual((calls, after, done.returncode), (["deps", "parse"], "parse", 0))

    def test_nothing_runs_when_the_build_compiled_all_or_there_is_no_dbt(self):
        before = manifest(model("SELECT 1"), model(None, "ephemeral"))
        self.assertEqual(self.complete(before)[:2], ([], before))
        self.assertEqual(self.complete(None, project=False)[:2], ([], None))

    def test_a_failed_compile_warns_and_keeps_the_manifest(self):
        _, after, done = self.complete(PARTIAL, status=1)
        self.assertEqual((after, done.returncode), (PARTIAL, 0))
        self.assertTrue(done.stdout.startswith("::warning::"))

    def test_a_failed_parse_stops_the_build(self):
        self.assertNotEqual(self.complete(None, status=1)[2].returncode, 0)


if __name__ == "__main__":
    unittest.main()
