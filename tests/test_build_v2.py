"""Tests of build_v2.py: what it hands to fdl, and what stops a publish."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import build_v2  # noqa: E402


def table(name, **more):
    return {"name": name, "fdl:files": [{"path": "a"}], "fdl:profile": {}, "schema": {"fields": []}, **more}


def manifest(*resources, **more):
    return {"fdl:ducklakeCatalog": {}, "resources": list(resources), **more}


class Folder(unittest.TestCase):
    """A repository whose dataset is in cities/a, with the models of the repository linked."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.top = Path(folder.name).resolve()
        self.source = self.top / "source"
        self.repository = self.top / "repository"
        self.city = self.repository / "cities/a"
        self.city.mkdir(parents=True)
        self.source.mkdir()
        self.write("models/main/x.sql", "SELECT 1")
        self.write("models/main/x.fdl.yml", "table: main.x\n")
        (self.city / "models").symlink_to("../../models")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.city)
        subprocess.run(["git", "init", "-q", str(self.repository)], check=True)
        build_v2.repository.cache_clear()
        self.addCleanup(build_v2.repository.cache_clear)
        patcher = patch.object(build_v2, "SOURCE", self.source)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, text):
        path = self.repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


class SourcesTest(Folder):
    def test_linked_folders_are_copied_and_ignored_files_are_not(self):
        self.write(".gitignore", "target/\nshared/\n")
        self.write("cities/a/README.md", "# A\n")
        self.write("cities/a/target/manifest.json", "{}")
        self.write("cities/a/shared/x.fdl.yml", "")
        build_v2.copy_sources(self.source)
        found = sorted(p.relative_to(self.source).as_posix() for p in self.source.rglob("*") if p.is_file())
        self.assertEqual(found, ["README.md", "models/main/x.fdl.yml", "models/main/x.sql"])
        self.assertFalse((self.source / "models").is_symlink())

    def test_a_model_has_its_path_in_the_repository_and_its_published_sql(self):
        nodes = {
            "linked": {"resource_type": "model", "schema": "main", "name": "x", "original_file_path": "models/main/x.sql"},
            "built": {"resource_type": "model", "schema": "main", "name": "y", "alias": "z", "compiled_code": "SELECT 2"},
            "package": {"resource_type": "test", "schema": "main", "name": "t", "original_file_path": "tests/t.sql"},
        }
        done = build_v2.complete({"nodes": nodes}, {"main.x": "SELECT 1", "main.z": "SELECT 1"})["nodes"]
        self.assertEqual(done["linked"]["original_file_path"], "models/main/x.sql")
        self.assertEqual(done["linked"]["compiled_code"], "SELECT 1")
        self.assertEqual(done["built"]["compiled_code"], "SELECT 2")
        self.assertEqual(done["package"]["original_file_path"], "tests/t.sql")

    def test_tables_of_the_pipelines_are_hidden_unless_described(self):
        (self.source / "x.fdl.yml").write_text("table: _source.described\n")
        build_v2.hide_internal(self.source, ["_source.log", "_source.described", "main.x"])
        written = [json.loads(p.read_text()) for p in (self.source / "internal").iterdir()]
        self.assertEqual(written, [{"table": "_source.log", "hidden": True}])


class CatalogTest(unittest.TestCase):
    def test_delete_files_end_with_their_data_file(self):
        import duckdb

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "metadata.db"
            with duckdb.connect() as con:
                con.execute(f"ATTACH 'ducklake:{path}' AS lake (DATA_PATH '{folder}/tables/', DATA_INLINING_ROW_LIMIT 0)")
                for name in ("ended", "live"):
                    con.execute(f"CREATE TABLE lake.{name} AS SELECT range AS i FROM range(5)")
                    con.execute(f"DELETE FROM lake.{name} WHERE i < 2")
                con.execute("DELETE FROM lake.ended")
            build_v2.end_deletes(path)
            with duckdb.connect(str(path)) as con:
                self.assertEqual(
                    con.execute(
                        "SELECT table_name, x.end_snapshot IS NOT DISTINCT FROM d.end_snapshot FROM ducklake_delete_file x "
                        "JOIN ducklake_data_file d USING (data_file_id) JOIN ducklake_table t ON t.table_id = d.table_id "
                        "WHERE x.end_snapshot IS NULL OR table_name = 'ended' ORDER BY ALL"
                    ).fetchall(),
                    [("ended", True), ("live", True)],
                )
                self.assertEqual(con.execute("SELECT count(*) FROM ducklake_delete_file WHERE end_snapshot IS NULL").fetchone(), (1,))


class StoreTest(Folder):
    def host(self):
        with patch.dict(os.environ, {"FDL_V2_STORE": str(self.top / "store")}):
            return build_v2.Host("a")

    def test_the_place_of_the_dataset_is_added_to_the_package(self):
        Path("datapackage.json").write_text('{"name": "a"}')
        host = self.host()
        given = build_v2.write_package(host)
        self.assertEqual(json.loads((self.source / "datapackage.json").read_text()), given)
        self.assertEqual(given["fdl:publish"]["remote"]["store"], f"{self.top}/store/")
        self.assertEqual(Path("datapackage.json").read_text(), '{"name": "a"}')

    def test_new_files_beside_published_ones_go_to_the_store(self):
        for name in ("new", "added", "deletes"):
            (self.source / "tables").mkdir(exist_ok=True)
            (self.source / "tables" / name).write_text(name)
        build_v2.move_mixed(
            self.host(),
            {
                "main.new": {"files": [{"path": "new"}]},
                "main.mixed": {"files": [{"path": "published", "deletes": {"path": "deletes"}}, {"path": "added"}]},
                "main.published": {"files": [{"path": "published"}]},
            },
        )
        self.assertEqual([p.name for p in (self.source / "tables").iterdir()], ["new"])
        self.assertEqual(sorted(p.name for p in (self.top / "store/tables").iterdir()), ["added", "deletes"])

    def test_fdl_gets_credentials_by_itself_except_to_pin(self):
        auth = {"store": "s3://test/prefix/", "region": "auto", "endpoint": "https://example.invalid"}
        with (
            patch.dict(os.environ, {"FDL_TOKEN": "login"}),
            patch.object(build_v2.publish_v2, "credentials", return_value=auth),
            patch.object(build_v2, "binary", return_value="fdl"),
            patch.object(build_v2.subprocess, "run") as run,
        ):
            host = build_v2.Host("a")
            for command in ("pin", "commit", "push"):
                host.fdl(command)
            config = Path(host.settings["AWS_CONFIG_FILE"]).read_text()
        self.assertIn('"credentials" "queria/a"', config)
        pin, *others = [c.kwargs["env"] for c in run.call_args_list]
        self.assertFalse({"FDL_TOKEN", "AWS_CONFIG_FILE"} & pin.keys())
        for env in others:
            self.assertEqual(env["FDL_TOKEN"], "login")
            self.assertLessEqual(host.settings.items(), env.items())

    def test_tables_that_cannot_be_compared_are_published(self):
        from fdl import catalog

        parent = self.top / "parent.json"
        parent.write_text("{}")
        host = Mock(**{"secrets.return_value": []})
        for result, same in ((catalog.CatalogError("Out of Memory Error"), False), ([True], True)):
            with (
                patch.object(build_v2, "PARENT", parent),
                patch.object(catalog, "same_contents", side_effect=result),
                patch("sys.stderr"),
            ):
                self.assertIs(build_v2.same_rows(host, 1), same)

    def test_only_datasets_on_queria(self):
        with patch.dict(os.environ, {"FDL_REMOTE": "https://example.com/a/"}), self.assertRaisesRegex(ValueError, "Not a dataset"):
            build_v2.Host("a")


class CheckTest(Folder):
    def check(self, made, parent=None, meta_only=False, python=frozenset()):
        with patch.object(build_v2.check_description, "is_older", return_value=False):
            build_v2.check(made, parent, meta_only, python)

    def test_only_tables_of_python_models_may_lose_their_sql(self):
        nodes = {"p": {"resource_type": "model", "schema": "main", "name": "y", "alias": "x", "language": "python"}}
        parent, made = manifest(table("main.x", **{"fdl:sql": "def model(dbt, session): ..."})), manifest(table("main.x"))
        self.check(made, parent, python=build_v2.python_models({"nodes": nodes}))
        with self.assertRaisesRegex(SystemExit, "main.x: lost its SQL"):
            self.check(made, parent)

    def test_the_next_build_needs_the_catalog(self):
        with self.assertRaisesRegex(RuntimeError, "DuckLake catalog"):
            self.check({"resources": []})

    def test_every_shown_table_is_read(self):
        unread = table("main.x")
        del unread["fdl:profile"]
        self.check(manifest(unread | {"hidden": True}))
        self.check(manifest(unread | {"fdl:hidden": True}))
        self.check(manifest(unread | {"fdl:files": []}))
        self.check(manifest(unread), meta_only=True)
        with self.assertRaisesRegex(RuntimeError, "main.x"):
            self.check(manifest(unread))

    def test_a_document_is_missing_only_while_the_repository_has_it(self):
        parent = manifest({"name": "README.md", "path": "assets/a"}, {"name": "old.md", "path": "assets/b"})
        self.check(manifest(), parent)
        (self.source / "README.md").write_text("# A\n")
        with self.assertRaisesRegex(RuntimeError, "README.md"):
            self.check(manifest(), parent)

    def test_a_lost_description_stops_the_publish(self):
        parent = manifest(table("main.x", description="X"))
        self.check(manifest(table("main.x", description="Y")), parent)
        with self.assertRaises(SystemExit):
            self.check(manifest(table("main.x")), parent)


if __name__ == "__main__":
    unittest.main()
