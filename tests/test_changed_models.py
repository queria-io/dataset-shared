"""changed_models.py のテスト。

実行: python -m unittest discover -s tests
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import changed_models  # noqa: E402

SHA = "0123456789abcdef0123456789abcdef01234567"
SHARED = "a" * 40


def _model(name, *parents, materialized="table", schema="main", database="d"):
    return {
        "resource_type": "model",
        "name": name,
        "schema": schema,
        "database": database,
        "package_name": "t",
        "config": {"materialized": materialized},
        "depends_on": {"nodes": [f"model.t.{p}" for p in parents]},
    }


class ProjectFoldersTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(
            changed_models.project_folders({}),
            ["models/", "macros/", "seeds/", "snapshots/", "tests/", "analyses/"],
        )

    def test_shared_macros_are_not_the_repository(self):
        folders = changed_models.project_folders({"macro-paths": ["macros", "shared/macros"], "model-paths": ["dbt/models/"]})
        self.assertIn("macros/", folders)
        self.assertIn("dbt/models/", folders)
        self.assertNotIn("shared/macros/", folders)


class OnlyProjectTest(unittest.TestCase):
    FOLDERS = ["models/", "macros/"]

    def _other(self, changed):
        with mock.patch("built_from._jobs", side_effect=lambda sha, path: {"sync": sha == SHA}):
            return changed_models.only_project(changed, self.FOLDERS, SHA, "f" * 40)

    def test_models_and_description(self):
        self.assertIsNone(self._other(["models/a.sql", "dbt_project.yml", "models/a.tabledoc.yml", "README.md"]))

    def test_other_code_builds_everything(self):
        for path in ("main.py", "profiles.yml", "uv.lock", "scripts/pin-upstream.sh"):
            self.assertEqual(self._other(["models/a.sql", path]), path)

    def test_workflow_inputs_changed(self):
        self.assertEqual(self._other([".github/workflows/sync.yml"]), ".github/workflows/sync.yml")

    def test_paths_the_workflow_ignores(self):
        ignored = ["worker/**", "coverage/**", ".github/workflows/coverage.yml"]
        with mock.patch("built_from._jobs", side_effect=lambda sha, path: {"sync": sha == SHA}):
            other = changed_models.only_project(
                ["models/a.sql", "worker/src/index.ts", ".github/workflows/coverage.yml"], self.FOLDERS, SHA, "f" * 40, ignored
            )
            self.assertIsNone(other)
            self.assertEqual(
                changed_models.only_project(["workers/x.py"], self.FOLDERS, SHA, "f" * 40, ignored), "workers/x.py"
            )


class OnlyProjectInFolderTest(unittest.TestCase):
    """paths-ignore patterns are from the repository's root; the changed paths from the dataset's folder."""

    def test_patterns_from_the_root(self):
        ignored = ["apis/geocoder/worker/**"]
        with mock.patch("built_from._jobs", side_effect=lambda sha, path: {"sync": sha == SHA}):
            self.assertIsNone(
                changed_models.only_project(
                    ["models/a.sql", "worker/src/index.ts"], ["models/"], SHA, "f" * 40, ignored, "apis/geocoder/"
                )
            )
            self.assertEqual(
                changed_models.only_project(["main.py"], ["models/"], SHA, "f" * 40, ignored, "apis/geocoder/"),
                "main.py",
            )


class OtherWorkflowTest(unittest.TestCase):
    """A dataset in a folder: only the workflow that runs its build can change what it builds."""

    def _other(self, path, prefix="apis/geocoder/"):
        with mock.patch("built_from._jobs", side_effect=lambda sha, path: {"sync": sha == SHA}):
            return changed_models.only_project(
                [path], ["models/"], SHA, "f" * 40, [], prefix, ".github/workflows/geocoder-sync.yml"
            )

    def test_other_workflow_is_left_out(self):
        self.assertIsNone(self._other(".github/workflows/maps-sync.yml"))

    def test_own_workflow_still_counts(self):
        self.assertEqual(self._other(".github/workflows/geocoder-sync.yml"), ".github/workflows/geocoder-sync.yml")

    def test_dataset_at_the_root_is_unchanged(self):
        self.assertEqual(self._other(".github/workflows/maps-sync.yml", ""), ".github/workflows/maps-sync.yml")


class IgnoresTest(unittest.TestCase):
    def test_patterns(self):
        self.assertTrue(changed_models.ignores("worker/**", "worker/src/a/index.ts"))
        self.assertTrue(changed_models.ignores("**.md", "docs/a/b.md"))
        self.assertTrue(changed_models.ignores("docs/*.md", "docs/b.md"))
        self.assertFalse(changed_models.ignores("docs/*.md", "docs/a/b.md"))
        self.assertFalse(changed_models.ignores("worker/**", "workers/a.ts"))
        self.assertFalse(changed_models.ignores("!worker/keep.ts", "worker/keep.ts"))


class WorkflowIgnoresTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.dir.name)
        Path(".github/workflows").mkdir(parents=True)
        Path(".github/workflows/sync.yml").write_text(
            "on:\n  push:\n    branches: [main]\n    paths-ignore:\n      - \"worker/**\"\n  workflow_dispatch:\n"
        )

    def tearDown(self):
        os.chdir(self.cwd)
        self.dir.cleanup()

    def test_reads_the_calling_workflow(self):
        env = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_REPOSITORY": "queria-io/geocoder",
            "GITHUB_WORKFLOW_REF": "queria-io/geocoder/.github/workflows/sync.yml@refs/heads/main",
        }
        with mock.patch.dict(os.environ, env):
            self.assertEqual(changed_models.workflow_ignores(), ["worker/**"])

    def test_outside_actions(self):
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": ""}):
            self.assertEqual(changed_models.workflow_ignores(), [])

    def test_negated_paths(self):
        Path(".github/workflows/sync.yml").write_text(
            "on:\n  push:\n    paths:\n      - \"apis/geocoder/**\"\n      - \"!apis/geocoder/worker/**\"\n"
        )
        env = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_REPOSITORY": "queria-io/apis",
            "GITHUB_WORKFLOW_REF": "queria-io/apis/.github/workflows/sync.yml@refs/heads/main",
        }
        with mock.patch.dict(os.environ, env):
            self.assertEqual(changed_models.workflow_ignores(), ["apis/geocoder/worker/**"])

    def test_from_the_dataset_folder(self):
        subprocess.run(["git", "init", "-q"], check=True)
        Path("apis/geocoder").mkdir(parents=True)
        os.chdir("apis/geocoder")
        env = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_REPOSITORY": "queria-io/apis",
            "GITHUB_WORKFLOW_REF": "queria-io/apis/.github/workflows/sync.yml@refs/heads/main",
        }
        with mock.patch.dict(os.environ, env):
            self.assertEqual(changed_models.workflow_ignores(), ["worker/**"])


class WithMissingTest(unittest.TestCase):
    NODES = {
        "model.t.base": _model("base"),
        "model.t.areas": _model("areas", "base"),
        "model.t.eph": _model("eph", "areas", materialized="ephemeral"),
        "model.t.parcels": _model("parcels", "eph"),
        "model.t.other": _model("other", "base", database="upstream"),
    }

    def test_parents_with_tables_are_not_run(self):
        existing = {("main", "base"), ("main", "areas"), ("main", "parcels")}
        self.assertEqual(
            changed_models.with_missing({"model.t.parcels"}, self.NODES, existing, "d"),
            {"model.t.parcels"},
        )

    def test_parent_dropped_by_a_hook_runs_through_ephemeral(self):
        # areas was dropped after parcels read it (a post-hook): parcels alone would find no table.
        existing = {("main", "base"), ("main", "parcels")}
        self.assertEqual(
            changed_models.with_missing({"model.t.parcels"}, self.NODES, existing, "d"),
            {"model.t.parcels", "model.t.areas"},
        )

    def test_missing_parents_of_missing_parents(self):
        self.assertEqual(
            changed_models.with_missing({"model.t.parcels"}, self.NODES, set(), "d"),
            {"model.t.parcels", "model.t.areas", "model.t.base"},
        )

    def test_names_are_compared_in_lower_case_and_by_alias(self):
        nodes = {"model.t.a": _model("a", "b"), "model.t.b": {**_model("b"), "alias": "Big"}}
        self.assertEqual(changed_models.with_missing({"model.t.a"}, nodes, {("main", "big")}, "d"), {"model.t.a"})


class SelectTest(unittest.TestCase):
    """When select builds every model, before any dbt runs."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.dir.name)
        Path("dbt_project.yml").write_text("name: t\n")

    def tearDown(self):
        os.chdir(self.cwd)
        self.dir.cleanup()

    def _select(self, message, changed=("models/a.sql",), shared_same=True):
        head = mock.Mock(message=message) if message is not None else None
        with mock.patch("fdl.repo.head", return_value=head), \
                mock.patch("built_from.changed_since", return_value=list(changed)), \
                mock.patch("built_from.checkout_commit", return_value="f" * 40), \
                mock.patch.object(changed_models, "shared_macros_same", return_value=shared_same), \
                mock.patch.object(changed_models, "workflow_ignores", return_value=[]), \
                mock.patch.object(changed_models, "previous_state", side_effect=AssertionError("ran dbt")):
            return changed_models.select(object(), "d")[0]

    def test_no_version_yet(self):
        self.assertIsNone(self._select(None))

    def test_version_without_shared_from(self):
        self.assertIsNone(self._select(f"build\n\nBuilt-From: {SHA}"))

    def test_other_code_changed(self):
        self.assertIsNone(self._select(f"build\n\nBuilt-From: {SHA}\nShared-From: {SHARED}", ["main.py"]))

    def test_shared_macros_changed(self):
        self.assertIsNone(self._select(f"build\n\nBuilt-From: {SHA}\nShared-From: {SHARED}", shared_same=False))

    def test_not_a_dbt_project(self):
        Path("dbt_project.yml").unlink()
        self.assertIsNone(self._select(f"build\n\nBuilt-From: {SHA}\nShared-From: {SHARED}"))


@unittest.skipUnless(shutil.which("dbt"), "dbt is not installed")
class ModifiedTest(unittest.TestCase):
    """dbt's state:modified+ against the project at an earlier commit, in a real repository."""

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
        Path("dbt_project.yml").write_text("name: t\nversion: '1.0.0'\nprofile: t\nconfig-version: 2\n")
        Path("profiles.yml").write_text(
            "t:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: ':memory:'\n"
        )
        Path("models").mkdir()
        Path("models/a.sql").write_text("select 1 as x\n")
        Path("models/b.sql").write_text("select x from {{ ref('a') }}\n")
        Path("models/c.sql").write_text("select 2 as y\n")
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "commit", "-q", "-m", "first"], check=True)
        self.sha = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    def tearDown(self):
        os.chdir(self.cwd)
        self.dir.cleanup()

    def _modified(self):
        with tempfile.TemporaryDirectory() as work:
            state = changed_models.previous_state(self.sha, Path(work), ".")
            ids, nodes = changed_models.modified(state, Path(work), ".")
        return ids, nodes

    def test_changed_model_and_what_reads_it(self):
        Path("models/a.sql").write_text("select 3 as x\n")
        ids, nodes = self._modified()
        self.assertEqual(ids, {"model.t.a", "model.t.b"})
        self.assertIn("model.t.c", nodes)

    def test_new_model(self):
        Path("models/d.sql").write_text("select 4 as z\n")
        self.assertEqual(self._modified()[0], {"model.t.d"})

    def test_nothing_changed(self):
        self.assertEqual(self._modified()[0], set())


@unittest.skipUnless(shutil.which("dbt"), "dbt is not installed")
class ModifiedInFolderTest(unittest.TestCase):
    """The same, with the dbt project in a folder of the repository."""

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
        os.chdir("apis/geocoder")
        Path("dbt_project.yml").write_text("name: t\nversion: '1.0.0'\nprofile: t\nconfig-version: 2\n")
        Path("profiles.yml").write_text(
            "t:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: ':memory:'\n"
        )
        Path("models/a.sql").write_text("select 1 as x\n")
        Path("models/b.sql").write_text("select 2 as y\n")
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "commit", "-q", "-m", "first"], check=True)
        self.sha = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    def tearDown(self):
        os.chdir(self.cwd)
        self.dir.cleanup()

    def test_changed_model(self):
        Path("models/a.sql").write_text("select 3 as x\n")
        with tempfile.TemporaryDirectory() as work:
            state = changed_models.previous_state(self.sha, Path(work), ".", "apis/geocoder/")
            ids, _ = changed_models.modified(state, Path(work), ".")
        self.assertEqual(ids, {"model.t.a"})


if __name__ == "__main__":
    unittest.main()
