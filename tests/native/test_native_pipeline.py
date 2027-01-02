"""Exercise the actual wheel, a dataset with no FDL dependency and a local store."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from importlib.metadata import version
from pathlib import Path

import duckdb

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from published_files import data_files
from publish_v2 import latest_entry

BUILD = SCRIPTS / "build-fdl.sh"


class NativePipeline(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.dataset = root / "dataset"
        self.store = root / "store"
        self.dataset.mkdir()
        self.env = {key: os.environ[key] for key in ("HOME", "PATH", "SSL_CERT_FILE") if key in os.environ}
        self.env.update(FDL_V2=str(Path(sys.executable).with_name("fdl")),
                        FDL_V2_STORE=str(self.store), FDL_REMOTE=self.store.as_uri() + "/",
                        FDL_AUTHOR="test", RUNNER_TEMP=str(root), UV_PYTHON="3.13")
        subprocess.run(["git", "init", "-q"], cwd=self.dataset, check=True)
        (self.dataset / ".gitignore").write_text(".venv/\n.fdl/\n")
        (self.dataset / "datapackage.json").write_text(json.dumps({"name": "demo", "id": "01912345-6789-7890-aaaa-0123456789ab"}))
        (self.dataset / "pyproject.toml").write_text(
            '[project]\nname="demo"\nversion="0.1.0"\nrequires-python=">=3.13"\ndependencies=["duckdb==' + version("duckdb") + '"]\n'
        )
        (self.dataset / "models").mkdir()
        (self.dataset / "numbers.fdl.yml").write_text("table: main.numbers\n")
        (self.dataset / "load.py").write_text("""
import importlib.util, os, sys
import duckdb
assert importlib.util.find_spec("fdl") is None
assert os.environ["FDL_NATIVE_BUILD"] == "1"
with duckdb.connect() as db:
    db.execute(f"ATTACH 'ducklake:sqlite:{os.environ['FDL_WORKING']}' AS lake (DATA_INLINING_ROW_LIMIT 0)")
    db.execute(f"CREATE OR REPLACE TABLE lake.numbers AS SELECT range AS i FROM range({int(sys.argv[1])})")
""")

    def build(self, rows, **overrides):
        return subprocess.run(["bash", BUILD, "python", "load.py", str(rows)], cwd=self.dataset,
                              env=self.env | overrides, capture_output=True, text=True, timeout=180)

    def test_missing_build_api_stops_before_cleaning_workspace(self):
        state = self.dataset / ".fdl"
        state.mkdir()
        marker = state / "marker"
        marker.touch()
        empty = self.dataset / "empty"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", empty], check=True)
        cli = empty / "bin/fdl"
        cli.write_text("#!/bin/sh\necho fdl 0.52.0\n")
        cli.chmod(0o755)
        for path in ("", str(cli)):
            with self.subTest(path=path):
                run = self.build(3, FDL_V2=path)
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn("FDL_V2", run.stderr)
                self.assertTrue(marker.exists())
                self.assertFalse(self.store.exists())
                self.assertFalse((self.dataset / "uv.lock").exists())

    def test_detached_writer_rejects_remote_and_legacy_stores(self):
        from fdl import fetch
        if not hasattr(fetch, "recovery_key"):
            return
        run = self.build(3, FDL_V2_STORE="", FDL_REMOTE="file:///invalid/")
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("isolated local FDL_V2_STORE", run.stderr)
        self.assertFalse(self.store.exists())
        self.store.mkdir()
        index = self.store / "datapackage.json"
        original = json.loads((self.dataset / "datapackage.json").read_bytes())
        commit = "01912345-6789-7890-aaaa-012345678901"
        old = {"fdl:version": "1.2.1", "fdl:commit": commit, "path": f"commits/{commit}.json",
               "hash": "sha256:" + "a" * 64}
        index.write_text(json.dumps(original | {"resources": [old]}))
        before = index.read_bytes()
        run = self.build(3)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("Cannot write legacy history", run.stderr)
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(list(self.store.iterdir()), [index])

    def test_explicit_local_migration(self):
        from importlib.util import find_spec
        if not find_spec("fdl.migration"):
            self.skipTest("requires host migrate")
        package = self.dataset / "datapackage.json"
        identity = json.loads(package.read_bytes())
        identifier = identity["id"]
        model = self.dataset / "sales.ossie.yaml"
        model.write_text("name: sales\n")
        package.write_text(json.dumps(identity | {"resources": [{"name": "metrics", "path": model.name}]}))
        commit = "01912345-6789-7890-aaaa-012345678901"
        (self.store / "commits").mkdir(parents=True)
        (self.store / "releases").mkdir()
        path = f"commits/{commit}.json"
        manifest = {"name": "demo", "fdl:id": identifier, "fdl:commit": commit,
                    "resources": [{"type": "table", "name": "main.numbers", "fdl:files": [],
                                   "schema": {"fields": [{"name": "i", "type": "integer"}]}}]}
        raw = json.dumps(manifest).encode()
        (self.store / path).write_bytes(raw)
        row = {"name": "1.2.1", "fdl:version": "1.2.1", "fdl:commit": commit, "path": path,
               "hash": "sha256:" + hashlib.sha256(raw).hexdigest()}
        index = self.store / "datapackage.json"
        index.write_text(json.dumps({"name": "demo", "profile": "data-package-catalog", "resources": [row]}))
        options = {"FDL_MIGRATED_ID": identifier, "FDL_MIGRATION_SHA256": hashlib.sha256(index.read_bytes()).hexdigest()}

        def files():
            return {p: p.read_bytes() for p in self.store.rglob("*") if p.is_file()}

        for changes, error in [({"FDL_MIGRATED_ID": commit}, "Migration ID"),
                               ({"FDL_MIGRATION_SHA256": "0" * 64}, "SHA-256 mismatch"),
                               ({}, "missing releases/")]:
            before = files()
            run = self.build(3, **(options | changes))
            self.assertNotEqual(run.returncode, 0)
            self.assertIn(error, run.stderr)
            self.assertEqual(files(), before)
        (self.store / "releases/1.2.1.json").write_text(json.dumps(row))
        before = files()
        loader = self.dataset / "load.py"
        original = loader.read_text()
        loader.write_text(original.replace("lake.numbers", "lake.different"))
        run = self.build(3, **options)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("Incomplete migration snapshot", run.stderr)
        self.assertEqual(files(), before)
        loader.write_text(original)
        run = self.build(3, **options)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(files(), before)
        source = Path(run.stdout.split("FDL_SOURCE=")[-1].splitlines()[0])
        head = (source / ".fdl/HEAD").read_text().strip()

        def apply(ref, **changes):
            return subprocess.run([sys.executable, "-Es", SCRIPTS / "build_v2.py", "migrate", "--yes", "--commit", ref],
                                  cwd=self.dataset, env=self.env | options | {"FDL_SOURCE": str(source)} | changes,
                                  capture_output=True, text=True, timeout=90)

        self.assertIn("prepared HEAD", apply(commit).stderr)
        self.assertIn("parameters changed", apply(head, FDL_MIGRATION_SHA256="0" * 64).stderr)
        self.assertEqual(files(), before)
        for _ in range(2):
            run = apply(head)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertEqual(self.entry_catalog(head), [(i,) for i in range(3)])
        first = json.loads(index.read_bytes())["resources"]
        manifest = json.loads((self.store / first[-1]["path"]).read_bytes())
        self.assertIn("metrics", [r["name"] for r in manifest["resources"]])
        checkpoint = self.store / "commits/legacy.json"
        saved = checkpoint.read_bytes()
        checkpoint.unlink()
        self.assertNotEqual(self.build(4, FDL_MIGRATED_ID=identifier).returncode, 0)
        checkpoint.write_bytes(saved)
        self.assertIn("FDL_MIGRATED_ID", self.build(3).stderr)
        root = self.dataset.parent
        (root / ".github").mkdir()
        (root / ".github/fdl-migrations.json").write_text(json.dumps({self.dataset.name: identifier}))
        for rows, expected in [(3, ["2.0.0"]), (5, ["2.0.0", "2.0.1"])]:
            run = self.build(rows, GITHUB_WORKSPACE=str(root), FDL_MIGRATION_MAP="1", FDL_CREATE="public",
                             FDL_V2=str(root / "unused-cli"), FDL_MIGRATION_CLI=self.env["FDL_V2"])
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            listing = json.loads(index.read_bytes())
            self.assertEqual(listing["id"], identifier)
            self.assertEqual(listing["resources"][0], row)
            self.assertEqual(listing["resources"][:2], first)
            self.assertEqual([r["name"] for r in listing["resources"][1:]], expected)
            for p, content in before.items():
                if p != index:
                    self.assertEqual(p.read_bytes(), content)
        current = files()
        self.assertIn("no longer the latest", apply(head).stderr)
        run = self.build(5, FDL_MIGRATED_ID=identifier, FDL_MIGRATION_SHA256=hashlib.sha256(index.read_bytes()).hexdigest())
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(files(), current)

    def entry_catalog(self, commit):
        """The rows that a reader gets from the catalog of the version, attached without options."""
        with duckdb.connect() as db:
            db.execute(f"ATTACH 'ducklake:{self.store}/commits/{commit}/metadata.db' AS entry (READ_ONLY)")
            return db.execute("SELECT i FROM entry.main.numbers ORDER BY i").fetchall()

    def test_untracked_input_in_repository_lock_stops_before_resolution(self):
        lock = self.dataset / "fdl-lock.json"
        original = json.dumps({"lockfileVersion": 1, "dependencies": {"demo": {"version": "1.0.0"}}})
        lock.write_text(original)
        run = self.build(3)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("repository lock requires matching verified inputs", run.stderr)
        self.assertEqual(lock.read_text(), original)
        self.assertFalse(self.store.exists())

    def test_dependency_lock_uses_the_selected_wheel(self):
        from fdl import fetch
        if not hasattr(fetch, "recovery_key"):
            return
        run = self.build(3)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        dependency = latest_entry("demo", lambda key: (self.store / key).read_bytes())
        package = {"name": "consumer", "id": "01912345-6789-7890-aaaa-0123456789cd",
                   "dependencies": {"demo": {"url": self.env["FDL_REMOTE"], "version": "*"}}}
        (self.dataset / "datapackage.json").write_text(json.dumps(package))
        target = self.store.parent / "consumer"
        run = self.build(4, FDL_V2_STORE=str(target), FDL_REMOTE=target.as_uri() + "/")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        entry = latest_entry("consumer", lambda key: (target / key).read_bytes())
        pin, = json.loads((target / entry["path"]).read_bytes())["dependencies"]
        self.assertEqual(pin["commit"], dependency["fdl:commit"])
        self.assertEqual(pin["hash"], dependency["hash"])

    def test_migrated_listing_preserves_id_and_visibility(self):
        package = self.dataset / "datapackage.json"
        original = json.loads(package.read_bytes())
        old = {"name": "demo", "fdl:id": original["id"], "fdl:undescribed": "hidden"}
        (self.dataset / "numbers.fdl.yml").unlink()
        for source, options, rows in [(old, {}, 3), (original, {"FDL_HIDE_UNDESCRIBED": "1"}, 4)]:
            package.write_text(json.dumps(source))
            run = self.build(rows, **options)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            entry = latest_entry("demo", lambda key: (self.store / key).read_bytes())
            manifest = json.loads((self.store / entry["path"]).read_bytes())
            self.assertEqual(manifest["id"], original["id"])
            self.assertNotIn("fdl:id", manifest)
            self.assertNotIn("fdl:undescribed", manifest)
            table, = [r for r in manifest["resources"] if r["name"] == "main.numbers"]
            self.assertTrue(table["fdl:hidden" if "fdl:version" in entry else "queria:hidden"])
            self.assertEqual(json.loads(package.read_bytes()), source)

    def test_local_publish_unchanged_and_update(self):
        policy = json.loads((SCRIPTS / "fdl_versions.json").read_bytes())
        self.assertEqual(version("fdl-cli"), os.getenv("FDL_TEST_CLI_VERSION", policy["default"]))

        def read(key):
            return (self.store / key).read_bytes()

        previous = None
        for rows in (3, 3, 5):
            run = self.build(rows)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertNotIn("fdl-cli", (self.dataset / "uv.lock").read_text())
            entry = latest_entry("demo", read)
            commit = entry["fdl:commit"]
            files = data_files({"name": "main.numbers"}, commit, self.env["FDL_REMOTE"], read)
            paths = [str(self.store / f["path"]) for f in files]
            with duckdb.connect() as db:
                actual = db.read_parquet(paths).order("i").fetchall()
            self.assertEqual(actual, [(i,) for i in range(rows)])
            if previous and rows == 3:
                self.assertIn("keeping its data files", run.stdout)
                self.assertEqual(commit, previous)
            if rows == 5:
                self.assertNotEqual(commit, previous)
                if "fdl:version" in entry:
                    self.assertEqual(json.loads(read(entry["path"]))["fdl:parent"], previous)
                else:
                    self.assertNotIn("fdl:parent", json.loads(read(entry["path"])))
                    self.assertEqual(json.loads(read(f"commits/{commit}/recovery.json"))["parent"], previous)
            if (self.store / f"commits/{commit}/recovery.json").is_file():
                entry_catalog = self.store / f"commits/{commit}/metadata.db"
                self.assertEqual(self.entry_catalog(commit), actual)
                if commit == previous:
                    self.assertEqual(entry_catalog.stat().st_mtime_ns, written)
                written = entry_catalog.stat().st_mtime_ns
            previous = commit
        if (self.store / f"commits/{commit}/recovery.json").is_file():
            # A new description alone shares the kept catalog, and has a catalog for readers too.
            (self.dataset / "numbers.fdl.yml").write_text("table: main.numbers\ndescription: Numbers\n")
            run = self.build(5)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            described = latest_entry("demo", read)["fdl:commit"]
            self.assertNotEqual(described, commit)
            self.assertEqual(self.entry_catalog(described), actual)
            # A catalog that is gone, as with versions published before, comes back with the next build.
            (self.store / f"commits/{described}/metadata.db").unlink()
            run = self.build(5)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertEqual(latest_entry("demo", read)["fdl:commit"], described)
            self.assertEqual(self.entry_catalog(described), actual)
