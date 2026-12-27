"""built_from.py のテスト。

実行: python -m unittest discover -s tests
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import built_from  # noqa: E402

SHA = "0123456789abcdef0123456789abcdef01234567"


class DescriptionTest(unittest.TestCase):
    def test_description_files(self):
        for path in (
            "tabledoc.yml",
            "README.md",
            "models/a/population.tabledoc.yml",
            "models/a/population.md",
            "models/README.md",
            "docs/index.md",
            "datapackage.json",
            "models/a/population.fdl.yml",
            "models/a/population.fdl.md",
        ):
            self.assertTrue(built_from.is_description(path), path)

    def test_code_and_other_files(self):
        for path in ("models/a/population.sql", "main.py", "uv.lock", "shared", "profiles.yml", "queria.yml", "dataset.yml"):
            self.assertFalse(built_from.is_description(path), path)


class KeepsDataTest(unittest.TestCase):
    """The workflows at two commits of a real repository."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.dir.name)
        for args in (
            ["init", "-q"],
            ["config", "user.email", "t@example.org"],
            ["config", "user.name", "t"],
            ["config", "commit.gpgsign", "false"],
        ):
            subprocess.run(["git", *args], check=True)
        self.before = self._commit("timeout_minutes: 120\n    secrets:\n      A: x\n")

    def tearDown(self):
        os.chdir(self.cwd)
        self.dir.cleanup()

    def _commit(self, tail):
        Path(".github/workflows").mkdir(parents=True, exist_ok=True)
        Path(".github/workflows/sync.yml").write_text(
            "name: Apply\njobs:\n  sync:\n    uses: o/r/.github/workflows/sync.yml@abc\n    with:\n      " + tail
        )
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "c"], check=True)
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()

    def test_description_and_other_settings(self):
        for path in ("README.md", "tabledoc.yml", ".github/dependabot.yml"):
            self.assertTrue(built_from.keeps_data(path, self.before, self.before), path)

    def test_code_and_shared(self):
        for path in ("models/a/population.sql", "main.py", "shared", ".dbtignore", "github/x.yml"):
            self.assertFalse(built_from.keeps_data(path, self.before, self.before), path)

    def test_time_limit_changed(self):
        after = self._commit("timeout_minutes: 240\n    secrets:\n      A: x\n")
        self.assertTrue(built_from.keeps_data(".github/workflows/sync.yml", self.before, after))

    def test_inputs_changed(self):
        after = self._commit("timeout_minutes: 120\n    secrets:\n      A: x\n      B: y\n")
        self.assertFalse(built_from.keeps_data(".github/workflows/sync.yml", self.before, after))

    def test_workflow_added(self):
        self.assertFalse(built_from.keeps_data(".github/workflows/new.yml", self.before, self.before))


class TrailerTest(unittest.TestCase):
    def test_reads_the_last_trailer(self):
        message = f"build\n\nBuilt-From: {'f' * 40}\nBuilt-From: {SHA}"
        self.assertEqual(built_from.built_from(message), SHA)

    def test_no_trailer(self):
        self.assertIsNone(built_from.built_from("build"))
        self.assertIsNone(built_from.built_from("Built-From: abc"))

    def test_shared_from(self):
        shared = "a" * 40
        message = f"build\n\nBuilt-From: {SHA}\nShared-From: {shared}"
        self.assertEqual(built_from.shared_from(message), shared)
        self.assertIsNone(built_from.shared_from(f"build\n\nBuilt-From: {SHA}"))

    def test_trailers_carry_both(self):
        shared = "a" * 40
        message = f"Update the description\n\nBuilt-From: {SHA}\nShared-From: {shared}"
        self.assertEqual(built_from.trailers(message), [f"Built-From: {SHA}", f"Shared-From: {shared}"])
        self.assertEqual(built_from.trailers(f"build\n\nBuilt-From: {SHA}"), [f"Built-From: {SHA}"])
        self.assertEqual(built_from.trailers("build"), [])


class ChangedSinceTest(unittest.TestCase):
    """A real repository: the commit recorded, then a change to the description or the code."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.dir.name)
        for args in (
            ["init", "-q"],
            ["config", "user.email", "t@example.org"],
            ["config", "user.name", "t"],
            ["config", "commit.gpgsign", "false"],
        ):
            subprocess.run(["git", *args], check=True)
        Path("tabledoc.yml").write_text("name: x\n")
        Path("main.py").write_text("print(1)\n")
        self.first = self._commit()

    def tearDown(self):
        os.chdir(self.cwd)
        self.dir.cleanup()

    def _commit(self):
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "commit", "-qm", "c"], check=True)
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()

    def _changed(self, head):
        env = {"GITHUB_ACTIONS": "true", "GITHUB_SHA": head}
        with mock.patch.dict(os.environ, env):
            return built_from.changed_since(self.first)

    def test_description_only(self):
        Path("tabledoc.yml").write_text("name: x\ntitle: X\n")
        head = self._commit()
        self.assertEqual(self._changed(head), ["tabledoc.yml"])

    def test_code_changed(self):
        Path("main.py").write_text("print(2)\n")
        head = self._commit()
        self.assertEqual(self._changed(head), ["main.py"])

    def test_non_ascii_path(self):
        Path("docs").mkdir()
        Path("docs/概要.md").write_text("x\n")
        head = self._commit()
        self.assertEqual(self._changed(head), ["docs/概要.md"])

    def test_code_moved_under_docs(self):
        Path("docs").mkdir()
        subprocess.run(["git", "mv", "main.py", "docs/main.py"], check=True)
        head = self._commit()
        self.assertEqual(sorted(self._changed(head)), ["docs/main.py", "main.py"])

    def test_outside_actions(self):
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "", "GITHUB_SHA": self.first}):
            self.assertIsNone(built_from.changed_since(self.first))

    def test_records_the_commit_checked_out(self):
        """A manual run started at self.first checks out the branch's head when its job starts."""
        Path("main.py").write_text("print(2)\n")
        head = self._commit()
        self.assertEqual(self._changed(self.first), ["main.py"])
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_SHA": self.first}):
            self.assertEqual(built_from.checkout_commit(), head)

    def test_no_repository(self):
        with tempfile.TemporaryDirectory() as empty, mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_SHA": SHA}):
            os.chdir(empty)
            try:
                self.assertIsNone(built_from.checkout_commit())
            finally:
                os.chdir(self.dir.name)


class DatasetInFolderTest(unittest.TestCase):
    """A dataset in a folder of a repository that holds other code too."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.dir.name)
        for args in (
            ["init", "-q"],
            ["config", "user.email", "t@example.org"],
            ["config", "user.name", "t"],
            ["config", "commit.gpgsign", "false"],
        ):
            subprocess.run(["git", *args], check=True)
        Path("apis/geocoder/models").mkdir(parents=True)
        Path("apis/geocoder/models/a.sql").write_text("select 1\n")
        Path("apis/geocoder/main.py").write_text("print(1)\n")
        Path("apis/places").mkdir(parents=True)
        Path("apis/places/main.py").write_text("print(1)\n")
        Path(".github/workflows").mkdir(parents=True)
        Path(".github/workflows/geocoder-sync.yml").write_text("jobs: {}\n")
        self.first = self._commit()
        os.chdir("apis/geocoder")

    def tearDown(self):
        os.chdir(self.cwd)
        self.dir.cleanup()

    def _commit(self):
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "commit", "-qm", "c"], check=True)
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()

    def _changed(self, head, folder="apis/geocoder"):
        env = {"GITHUB_ACTIONS": "true", "GITHUB_SHA": head, built_from.WORKING_DIRECTORY: folder}
        with mock.patch.dict(os.environ, env):
            return built_from.changed_since(self.first)

    def test_prefix(self):
        with mock.patch.dict(os.environ, {built_from.WORKING_DIRECTORY: "apis/geocoder/"}):
            self.assertEqual(built_from.dataset_prefix(), "apis/geocoder/")
        with mock.patch.dict(os.environ, {built_from.WORKING_DIRECTORY: ""}):
            self.assertEqual(built_from.dataset_prefix(), "")

    def test_without_working_directory(self):
        """A build the Apply's directory runs in a folder sees the whole repository, as before."""
        Path("../places/main.py").write_text("print(2)\n")
        Path("README.md").write_text("x\n")
        head = self._commit()
        self.assertEqual(sorted(self._changed(head, "")), ["apis/geocoder/README.md", "apis/places/main.py"])

    def test_paths_from_the_folder(self):
        Path("models/a.sql").write_text("select 2\n")
        Path("README.md").write_text("x\n")
        head = self._commit()
        self.assertEqual(sorted(self._changed(head)), ["README.md", "models/a.sql"])

    def test_other_folders_left_out(self):
        Path("../places/main.py").write_text("print(2)\n")
        head = self._commit()
        self.assertEqual(self._changed(head), [])

    def test_root_workflows_kept(self):
        Path("../../.github/workflows/geocoder-sync.yml").write_text("jobs: {a: 1}\n")
        head = self._commit()
        self.assertEqual(self._changed(head), [".github/workflows/geocoder-sync.yml"])

    def test_github_folder_inside_left_out(self):
        Path(".github/workflows").mkdir(parents=True)
        Path(".github/workflows/sync.yml").write_text("jobs: {}\n")
        head = self._commit()
        self.assertEqual(self._changed(head), [])


class AsDatasetSeesTest(unittest.TestCase):
    def test_whole_repository(self):
        paths = ["main.py", ".github/workflows/sync.yml", "worker/x.ts"]
        self.assertEqual(built_from.as_dataset_sees(paths, ""), paths)

    def test_folder(self):
        paths = ["apis/geocoder/main.py", "apis/geocoder/.github/x.yml", "apis/places/main.py", ".github/workflows/s.yml"]
        self.assertEqual(
            built_from.as_dataset_sees(paths, "apis/geocoder/"), ["main.py", ".github/workflows/s.yml"]
        )


class DescriptionOnlyTest(unittest.TestCase):
    """Whether to skip, given the paths changed since the commit apply records."""

    WITH_DESCRIPTION = {"tables": {"_tabledoc.tables": {}, "main.towns": {}}}

    def _check(self, changed, indexed=WITH_DESCRIPTION):
        head = mock.Mock(message=f"build\n\nBuilt-From: {SHA}")
        with mock.patch("fdl.repo.head", return_value=head), \
                mock.patch("fdl.diff.indexed", return_value=indexed), \
                mock.patch.object(built_from, "changed_since", return_value=changed), \
                mock.patch.object(built_from, "checkout_commit", return_value="f" * 40), \
                mock.patch.object(built_from, "_jobs", side_effect=lambda sha, path: {"sync": sha == SHA}):
            return built_from.description_only(object())

    def test_description_changed(self):
        self.assertEqual(self._check(["tabledoc.yml"]), SHA)

    def test_code_changed(self):
        self.assertIsNone(self._check(["tabledoc.yml", "main.py"]))

    def test_version_with_only_an_earlier_schema_builds(self):
        # tabledoc load does not read the earlier _queria and _meta schemas
        for schema in ("_queria", "_meta"):
            self.assertIsNone(self._check(["tabledoc.yml"], {"tables": {f"{schema}.tables": {}}}), schema)

    def test_version_before_meta(self):
        self.assertIsNone(self._check(["tabledoc.yml"], {"tables": {"main.towns": {}}}))

    def test_ci_changed(self):
        self.assertEqual(self._check([".github/dependabot.yml"]), SHA)

    def test_workflow_inputs_changed(self):
        self.assertIsNone(self._check([".github/workflows/sync.yml"]))

    def test_shared_moved(self):
        self.assertIsNone(self._check([".github/workflows/sync.yml", "shared"]))

    def test_nothing_changed_builds(self):
        self.assertIsNone(self._check([]))

    def test_a_version_of_v2_is_read_from_its_manifest(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(built_from, "changed_since", return_value=["datapackage.json"]), \
                mock.patch.object(built_from, "checkout_commit", return_value="f" * 40):
            manifest = Path(folder, "parent.json")
            self.assertEqual(built_from.message_of(str(manifest)), "")
            manifest.write_text(json.dumps({"fdl:message": f"build\n\nBuilt-From: {SHA}"}))
            message = built_from.message_of(str(manifest))
            self.assertEqual(built_from.only_description_since(message), SHA)
            self.assertIsNone(built_from.only_description_since("build"))


if __name__ == "__main__":
    unittest.main()
