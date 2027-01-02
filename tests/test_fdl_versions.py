import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import fdl_versions as versions
import check_fdl


class VersionTest(unittest.TestCase):
    def setUp(self):
        self.policy = versions.load()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def resolve(self, **env):
        return versions.resolve(self.policy, env, [self.root])

    def test_migration_writer_is_opt_in(self):
        env = dict(GITHUB_REPOSITORY="queria-io/dataset-calendar")
        self.assertEqual(self.resolve(**env)["version"], "0.55.0")
        env["FDL_MIGRATED_ID"] = "01a2afc1-ca78-762b-bc7b-8c94ce12dc82"
        writer = self.resolve(**env)
        self.assertEqual(writer["version"], "0.56.1")
        self.assertEqual(writer["sha256"], self.policy["python_wheels"]["0.56.1"])
        self.assertEqual(versions.resolve(self.policy, env, [self.root], staging=True)["version"], "0.55.0")
        self.policy.pop("migration")
        with self.assertRaisesRegex(ValueError, "migration wheel"):
            self.resolve(**env)

    def test_declared_package_needs_no_repository_setup(self):
        self.assertEqual(self.resolve()["enabled"], "false")
        (self.root / "datapackage.json").write_text("{}")
        self.assertEqual(self.resolve()["enabled"], "true")
        (self.root / "tabledoc.yml").touch()
        self.assertEqual(self.resolve()["enabled"], "false")
        self.assertEqual(self.resolve(PLACES_FDL_V2="true")["enabled"], "true")

    def test_select_once_for_the_schema_and_download(self):
        for name in ["queria-io/ontology", "queria-io/dataset-calendar", "queria-io/dataset-insee"]:
            env = dict(GITHUB_REPOSITORY=name)
            result = self.resolve(**env)
            with patch.dict(os.environ, env):
                self.assertEqual(check_fdl.tag(), "cli-v" + result["version"])
            old = dict(FDL_V2_VERSION=result["version"], FDL_V2_SHA256=result["sha256"])
            self.assertEqual(self.resolve(**env, **old), result)
            for bad in ({"FDL_V2_VERSION": result["version"]}, old | {"FDL_V2_SHA256": "0"*64}):
                with self.assertRaises(ValueError):
                    self.resolve(**env, **bad)
        self.assertEqual(versions.version_for("queria-io/ontology"), "0.55.0")
        self.assertEqual(versions.version_for("queria-io/dataset-insee"), self.policy["default"])

    def test_nested_packages_and_staging(self):
        child = self.root / "child"
        child.mkdir()
        (child / "datapackage.json").touch()
        self.assertEqual(versions.resolve(self.policy, {}, [self.root, child])["enabled"], "true")
        env = {"GITHUB_REPOSITORY": "queria-io/ontology", "FDL_V2_VERSION": "ignored"}
        result = versions.resolve(self.policy, env, [], staging=True)
        self.assertEqual(result["version"], "0.55.0")
        # Exercise the override separately even when all live versions match.
        self.policy["staging_check"] = "0.52.0"
        for name in ("dataset-calendar", "ontology", "dataset-insee"):
            repo = "queria-io/" + name
            result = versions.resolve(self.policy, {"GITHUB_REPOSITORY": repo}, [], staging=True)
            expected = self.policy["staging_check"] if name == "dataset-insee" else "0.55.0"
            self.assertEqual(result["sha256"], self.policy["python_wheels"][expected])

    def test_unknown_staging_wheel(self):
        path = self.root / "policy.json"
        self.policy["staging_versions"]["queria-io/ontology"] = "unknown"
        path.write_text(json.dumps(self.policy))
        with self.assertRaisesRegex(ValueError, "staging wheel"):
            versions.load(path)

    def test_invalid_pins_fail_before_download(self):
        path = self.root / "policy.json"
        self.policy["python_wheels"][self.policy["default"]] = "abc"
        path.write_text(json.dumps(self.policy))
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            versions.load(path)

    def test_rust_only_wheels_cannot_replace_python_tools(self):
        path = self.root / "policy.json"
        for version in ("0.51.0", "0.50", "latest"):
            with self.subTest(version=version):
                path.write_text(json.dumps(self.policy | {"python_cli": version}))
                with self.assertRaisesRegex(ValueError, "python_cli"):
                    versions.v1_version(versions.load(path))

    def test_python_helpers_match_the_policy(self):
        self.assertIn('fdl-cli==' + versions.v1_version(self.policy) + '"', (SCRIPTS / "publish_v2.py").read_text())

    def test_native_settings_do_not_require_a_v1_pin(self):
        del self.policy["python_cli"]
        path = self.root / "policy.json"
        path.write_text(json.dumps(self.policy))
        (self.root / "datapackage.json").touch()
        self.assertEqual(versions.resolve(versions.load(path), {}, [self.root])["artifact"], "wheel")

    def test_central_readers_and_parallel_override(self):
        self.policy["repositories"]["queria-io/example"] = {"parallel": True, "readers": "true"}
        resolved = self.resolve(GITHUB_REPOSITORY="queria-io/example", FDL_V2_READERS="v1")
        self.assertEqual((resolved["enabled"], resolved["readers"]), ("true", "true"))

    def test_default_python_release(self):
        for repo in ("dataset-calendar", "dataset-gleif", "dataset-example"):
            name = "queria-io/" + repo
            self.assertNotIn(name, self.policy["repositories"])
            result = self.resolve(GITHUB_REPOSITORY=name, FDL_V2="true")
            self.assertEqual((result["version"], result["artifact"]), ("0.55.0", "wheel"))
            self.assertEqual(result["sha256"], self.policy["python_wheels"]["0.55.0"])

    def test_spatial_upstreams_publish_both_without_changing_readers(self):
        for slug in ("geospatial", "nlftp"):
            result = self.resolve(GITHUB_REPOSITORY="queria-io/dataset-" + slug)
            self.assertEqual((result["enabled"], result["readers"]), ("true", ""))

    def test_gleif_uses_python_release(self):
        result = self.resolve(GITHUB_REPOSITORY="queria-io/dataset-gleif", FDL_V2="true", FDL_V2_READERS="true")
        self.assertEqual((result["version"], result["artifact"], result["enabled"], result["readers"]),
                         ("0.55.0", "wheel", "true", "true"))

    def test_all_configured_publishers_use_python(self):
        self.assertFalse(self.policy["linux_x86_64"])
        for name in (*self.policy["repositories"], "queria-io/ontology"):
            result = self.resolve(GITHUB_REPOSITORY=name)
            self.assertEqual((result["version"], result["artifact"]), ("0.55.0", "wheel"))
        with self.assertRaisesRegex(ValueError, "conflicting"):
            self.resolve(GITHUB_REPOSITORY="queria-io/ontology", FDL_V2_VERSION="0.51.0", FDL_V2_SHA256="a"*64)

    def test_former_workflow_pin(self):
        public = self.resolve(GITHUB_REPOSITORY="queria-io/dataset-positive-ryouritsu")
        self.assertEqual((public["version"], public["enabled"]), ("0.55.0", "true"))

    def test_check_active_and_candidate_once(self):
        for active, count in (("0.55.0", 1), ("0.51.0", 2), ("2.0.0-alpha.8", 2)):
            with patch.object(check_fdl, "tag", return_value="cli-v" + active), patch.object(
                check_fdl, "problems", return_value=[]
            ) as check:
                self.assertEqual(check_fdl.main([]), 0)
                self.assertEqual(check.call_count, count)

    def test_isolated_wheel_and_schema(self):
        from io import BytesIO
        path = self.root / "policy.json"
        version = "0.53.0"
        self.policy["python_wheels"][version] = "b" * 64
        self.policy["linux_x86_64"]["2.0.0-alpha.8"] = "a" * 64
        self.policy["default"] = "2.0.0-alpha.8"
        self.policy["staging_check"] = version
        path.write_text(json.dumps(self.policy))
        policy = versions.load(path)
        resolved = versions.resolve(policy, {}, [], staging=True)
        self.assertEqual((resolved["artifact"], resolved["sha256"]), ("wheel", "b" * 64))
        self.assertEqual(versions.resolve(policy, {}, [])["artifact"], "tar")
        with patch.object(versions, "load", return_value=policy), patch.object(
            check_fdl, "urlopen", return_value=BytesIO(b"{}")
        ) as get:
            check_fdl.download("table", "cli-v" + version)
            self.assertIn("/src/fdl/schemas/v2/table.json", get.call_args.args[0])
        self.policy["linux_x86_64"][version] = "a" * 64
        path.write_text(json.dumps(self.policy))
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            versions.load(path)

    def test_reject_damaged_artifacts_before_install(self):
        import subprocess
        script = (SCRIPTS / "install-fdl.sh").read_text()
        for artifact, name in (("wheel", "fdl_cli-0.53.0-py3-none-any.whl"),
                               ("tar", "fdl-x86_64-unknown-linux-gnu.tar.gz")):
            work = self.root / artifact
            work.mkdir()
            (work / name).write_bytes(b"damaged")
            local = script.replace("https://github.com/queria-io/fdl/releases/download/cli-v$FDL_VERSION",
                                   work.as_uri())
            result = subprocess.run(["bash", "-c", local], capture_output=True, env=dict(
                os.environ, RUNNER_TEMP=str(work), FDL_VERSION="0.53.0", FDL_ARTIFACT=artifact,
                FDL_SHA256="a" * 64, GITHUB_OUTPUT=str(work / "output")))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"FAILED", result.stdout)
            self.assertFalse((work / "output").exists())
