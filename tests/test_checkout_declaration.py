"""The HTTP hint must never override the checkout or an explicit branch."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


class CheckoutTest(unittest.TestCase):
    def setUp(self):
        steps = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows/sync.yml").read_text())["jobs"]["sync"]["steps"]
        self.scripts = {step["id"]: step["run"] for step in steps if "id" in step and "run" in step}
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def execute(self, step, **extra):
        out = self.root / "outputs"
        out.write_text("")
        env = dict(os.environ, GITHUB_OUTPUT=str(out), GITHUB_REPOSITORY="queria-io/dataset-example",
                   GITHUB_SHA="a" * 40, HAS_OVERRIDES="false", **extra)
        subprocess.run(["bash", "-e", "-c", self.scripts[step]], cwd=self.root, env=env, check=True)
        return out.read_text()

    def test_hint(self):
        curl = self.root / "curl"
        curl.write_text('#!/bin/bash\necho "$STATUS"\n')
        curl.chmod(0o755)
        for path, status, expected in [("", "200", True), ("nested/data", "200", True),
                                       ("../data", "200", False), ("/tmp", "200", False),
                                       ("data", "404", False), ("data", "500", False)]:
            result = self.execute("hint", ROOT=path, STATUS=status, PATH=f"{self.root}:{os.environ['PATH']}")
            self.assertEqual("found=true" in result, expected)

    def test_serial_fallback(self):
        self.scripts["shared"] = 'git() { if [[ "$1" == ls-remote ]]; then echo found; else command git "$@"; fi; }\n' + self.scripts["shared"]
        root = self.root / "nested/data"
        (root / "scripts").mkdir(parents=True)
        (root / "datapackage.json").write_text("{}")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        def check(ref, pin="", eligible="true"):
            self.assertEqual(self.execute("shared", ROOT="nested/data", SHARED_REF=pin,
                                          ELIGIBLE=eligible), f"ref={ref}\n")
        check("stable")
        (root / "scripts/inputs.json").write_text("{}")
        check("stable")
        subprocess.run(["git", "add", "nested"], cwd=self.root, check=True)
        check("main")
        check("stable", pin="stable")
        check("stable", eligible="")
        (root / "tabledoc.yml").touch()
        check("stable")
