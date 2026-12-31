"""Exercise release selection and the staging / Apply installer without publishing."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import check_fdl
import fdl_versions


class WheelTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.policy = fdl_versions.load()
        self.policy["python_wheels"] = {"0.52.0": "a" * 64}
        self.policy["staging_check"] = "0.52.0"
        self.policy["repositories"]["queria-io/dataset-example"] = {"version": "0.52.0"}
        self.path = self.root / "versions.json"

    def load(self):
        self.path.write_text(json.dumps(self.policy))
        return fdl_versions.load(self.path)

    def test_select_artifact_and_schema(self):
        policy = self.load()
        env = {"GITHUB_REPOSITORY": "queria-io/dataset-example", "FDL_V2": "true"}
        for staging in (False, True):
            result = fdl_versions.resolve(policy, env, [], staging)
            self.assertEqual((result["artifact"], result["sha256"]), ("wheel", "a"*64))
        self.assertEqual(fdl_versions.resolve(policy, {}, [])["artifact"], "binary")
        with patch.object(fdl_versions, "load", return_value=policy), patch.object(
            check_fdl, "urlopen", return_value=io.BytesIO(b"{}")
        ) as get:
            check_fdl.download("table", "cli-v0.52.0")
            self.assertTrue(get.call_args.args[0].endswith("/cli-v0.52.0/src/fdl/schemas/v2/table.json"))

    def test_reject_invalid_release(self):
        for v, digest in [("0.51.0", "a"*64), ("0.52.0", "bad"), ("../x", "a"*64)]:
            with self.subTest(v), self.assertRaises(ValueError):
                self.policy["python_wheels"] = {v: digest}
                self.load()

    def test_workflow_sets_up_uv_first(self):
        jobs = yaml.safe_load((ROOT / ".github/workflows/sync.yml").read_text())["jobs"]
        found = set()
        for job in jobs.values():
            steps = job.get("steps", [])
            for i, step in enumerate(steps):
                if "install-fdl.sh" not in step.get("run", ""):
                    continue
                found.add(step["id"])
                self.assertIn("outputs.artifact", step["env"]["FDL_ARTIFACT"])
                self.assertTrue(any("setup-uv@" in s.get("uses", "") for s in steps[:i]))
        self.assertEqual(found, {"staging-binary", "fdl-v2"})

    def test_checksum_before_install_and_version_check(self):
        def command(name, body):
            p = self.root / name
            p.write_text("#!/bin/bash\nset -eu\n" + body)
            p.chmod(0o755)

        command("curl", """[[ "${!#}" == */cli-v0.52.0/fdl_cli-0.52.0-py3-none-any.whl ]]
while [[ "$1" != -o ]]; do shift; done
printf wheel > "$2"
""")
        command("uv", """touch "$RUNNER_TEMP/installed"
if [[ "$1" == venv ]]; then mkdir -p "${!#}/bin"; exit; fi
[[ "$1 $2" == "pip install" && "$(cat "${!#}")" == wheel ]]
printf '#!/bin/bash\\necho fdl %s\\n' "$MOCK_VERSION" > "$RUNNER_TEMP/fdl-v2/venv/bin/fdl"
chmod +x "$RUNNER_TEMP/fdl-v2/venv/bin/fdl"
""")
        digest = hashlib.sha256(b"wheel").hexdigest()
        for i, (sha, version) in enumerate([("0"*64, "0.52.0"), (digest, "0.51.0"), (digest, "0.52.0")]):
            tmp = self.root / str(i)
            tmp.mkdir()
            output = tmp / "output"
            env = dict(os.environ, PATH=str(self.root)+":"+os.environ["PATH"], FDL_VERSION="0.52.0",
                       FDL_SHA256=sha, FDL_ARTIFACT="wheel", RUNNER_TEMP=str(tmp),
                       GITHUB_OUTPUT=str(output), MOCK_VERSION=version)
            proc = subprocess.run(["bash", SCRIPTS / "install-fdl.sh"], env=env, capture_output=True)
            self.assertEqual((tmp / "installed").exists(), sha == digest)
            if i < 2:
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(output.exists())
            else:
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(output.read_text().strip(), f"path={tmp}/fdl-v2/venv/bin/fdl")
