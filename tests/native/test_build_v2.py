"""Tests of build_v2.py: what it hands to fdl, and what stops a publish."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import build_v2  # noqa: E402


def table(name, **more):
    return {"name": name, "fdl:files": [{"path": "a"}], "fdl:profile": {}, "schema": {"fields": []}, **more}


def manifest(*resources, **more):
    return {"fdl:ducklakeCatalog": {}, "resources": list(resources), **more}


class NativeBuildTest(unittest.TestCase):
    def test_registered_remote_binds_name_and_reuses_scoped_credentials(self):
        api = build_v2.publish_v2
        with (patch.dict(os.environ, {"FDL_MIGRATED_ID": "expected"}, clear=True),
              patch.object(api, "credentials") as credentials, patch.object(api, "storage") as storage,
              patch.object(api, "aws", return_value={})):
            with patch.dict(os.environ, {"FDL_REMOTE": "https://data.queria.io/datasets/queria/other/"}):
                with self.assertRaisesRegex(ValueError, "target differs"):
                    build_v2.Host("demo")
            credentials.assert_not_called()
            credentials.return_value = {"store": "s3://example/demo/", "fdl_id": "wrong"}
            with self.assertRaisesRegex(ValueError, "ID differs"):
                build_v2.Host("demo")
            credentials.reset_mock()
            credentials.return_value["fdl_id"] = "expected"
            storage.return_value = ({"one": b"1"}.get, None, None)
            host = build_v2.Host("demo")
            self.addCleanup(host.config.cleanup)
            self.assertEqual(host.read("one"), b"1")
            self.assertIsNone(host.read("absent"))
            credentials.assert_called_once_with("queria/demo")


    def test_build_and_reader_share_the_wheel_environment(self):
        with patch.object(build_v2, "build") as api:
            with patch.object(build_v2, "PARENT") as parent:
                parent.exists.return_value = True
                host = Mock(**{"secrets.return_value": ["setup"]})
                api.same_contents.return_value = True
                self.assertTrue(build_v2.same_rows(host, 3))
                api.same_contents.assert_called_once_with(
                    build_v2.WORKING, 3, data=build_v2.SOURCE / "tables", setup=["setup"]
                )

    def test_local_wheel_credentials_do_not_import_v1(self):
        with patch.dict(os.environ, {"FDL_NATIVE_BUILD": "1", "QUERIA_TOKEN": "token"}, clear=True), \
             patch.dict(sys.modules, {"fdl.stores": None}):
            self.assertIn("FDL_NATIVE_BUILD", build_v2.publish_v2.LOGIN)
            self.assertEqual(build_v2.publish_v2.local_token("a/b"), "token")
            del os.environ["QUERIA_TOKEN"]
            with self.assertRaisesRegex(RuntimeError, "QUERIA_TOKEN"):
                build_v2.publish_v2.local_token("a/b")


class Folder(unittest.TestCase):
    """A repository whose dataset is in cities/a, with the models of the repository linked."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.object(build_v2, "DETACHED", False))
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
    def test_child_packages_have_their_own_descriptions(self):
        import fdl_files
        self.write("cities/a/child/datapackage.json", "{}")
        self.write("cities/a/child/model.fdl.yml", "table: main.child")
        self.write("cities/a/own.fdl.yml", "table: main.own")
        build_v2.copy_sources(self.source)
        self.assertFalse((self.source / "child").exists())
        self.assertTrue((self.source / "own.fdl.yml").exists())
        names = [name for name, _ in fdl_files.files(Path("."))]
        self.assertIn("own.fdl.yml", names)
        self.assertNotIn("child/model.fdl.yml", names)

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

    def test_local_annotations_preserve_visibility_and_opt_in_sql(self):
        from fdl_files import files
        nodes = {
            "day": {"resource_type": "model", "schema": "a", "name": "day", "compiled_code": " SELECT 1 ",
                    "depends_on": {"nodes": ["ephemeral"]}},
            "ephemeral": {"resource_type": "model", "schema": "a", "name": "temp",
                          "depends_on": {"nodes": ["raw"]}},
            "raw": {"resource_type": "model", "schema": "a", "name": "raw", "language": "python",
                    "compiled_code": "not SQL"},
        }
        for sql in (False, True):
            folder = self.source / str(sql)
            folder.mkdir()
            (folder / "day.fdl.yml").write_text("table: a.day\n")
            with patch.dict(os.environ, FDL_HIDE_UNDESCRIBED="1"):
                build_v2.local_metadata(folder, ["a.day", "a.raw"], {"sql": sql}, {"nodes": nodes})
            values = {t["table"]: t for p, t in files(folder) if p.startswith("internal/")}
            self.assertEqual(values["a.raw"], {"table": "a.raw", "queria:hidden": True})
            expected = {"table": "a.day", "queria:dependsOn": ["a.raw"]}
            if sql:
                expected["queria:sql"] = "SELECT 1"
            self.assertEqual(values["a.day"], expected)

    def test_tables_of_the_pipelines_are_hidden_unless_described(self):
        (self.source / "x.fdl.yml").write_text("table: _source.described\n")
        build_v2.hide_internal(self.source, ["_source.log", "_source.described", "main.x"])
        written = [json.loads(p.read_text()) for p in (self.source / "internal").iterdir()]
        self.assertEqual(written, [{"table": "_source.log", "hidden": True}])


class CatalogTest(unittest.TestCase):
    def test_delete_files_end_with_their_data_file(self):
        import duckdb

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "metadata.db"
            working = path.with_suffix(".sqlite")
            data = path.parent / "tables"
            build_v2.build.start(working, data=data, published="https://example.com/tables/")
            with duckdb.connect() as con:
                con.execute(f"ATTACH 'ducklake:sqlite:{working}' AS lake (DATA_PATH '{data}/', DATA_INLINING_ROW_LIMIT 0)")
                for name in ("ended", "live"):
                    con.execute(f"CREATE TABLE lake.{name} AS SELECT range AS i FROM range(5)")
                    con.execute(f"DELETE FROM lake.{name} WHERE i < 2")
                con.execute("DELETE FROM lake.ended")
            build_v2.build.freeze(working, path, published="https://example.com/tables/")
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

    def test_listing_and_dataset_identity_follow_the_selected_cli(self):
        original = {"name": "a", "fdl:id": "stable", "fdl:undescribed": "hidden",
                    "$schema": "https://fdl.queria.io/schemas/dataset/v1.json",
                    "resources": [{"fdl:id": 4}]}
        new = {"name": "a", "id": "stable", "$schema": "https://fdl.queria.io/schemas/v2/dataset.json",
               "resources": [{"fdl:id": 4}]}
        host = self.host()
        for codes in ([2], [0, 2], [0, 0]):
            for source, env in [(original, {}), (new, {"FDL_HIDE_UNDESCRIBED": "1"})]:
                Path("datapackage.json").write_text(json.dumps(source))
                with (
                    self.subTest(codes=codes, env=env),
                    patch.dict(os.environ, env, clear=True),
                    patch.object(build_v2, "binary", return_value="fdl"),
                    patch.object(build_v2.subprocess, "run",
                                 side_effect=[subprocess.CompletedProcess([], code) for code in codes]) as run,
                ):
                    given, _ = build_v2.write_package(host)
                    self.assertEqual(given["id"], "stable")
                    self.assertNotIn("fdl:id", given)
                    self.assertEqual(given["$schema"], source["$schema"] if codes == [2] else new["$schema"])
                    self.assertEqual(given["resources"], new["resources"])
                    if len(codes) == 2:
                        run.assert_called_with(["fdl", "config", "listing", "--help"], capture_output=True)
                        config = json.loads((self.source / ".fdl/config.json").read_bytes())
                        self.assertEqual(config.get("listing"), {"hideUndescribed": True} if codes[-1] == 0 else None)
                    if codes[-1] == 0:
                        self.assertEqual(given, new)
                    else:
                        self.assertEqual(given["fdl:undescribed"], "hidden")
                    self.assertEqual(json.loads(Path("datapackage.json").read_bytes()), source)

        Path("datapackage.json").write_text(json.dumps(original | {"id": "stable"}))
        with patch.dict(os.environ, {"FDL_HIDE_UNDESCRIBED": "0"}), patch.object(build_v2, "binary", return_value="fdl"), \
                patch.object(build_v2.project_settings, "supports_config", return_value=True):
            given, _ = build_v2.write_package(host)
            self.assertEqual(given, new)
            self.assertNotIn("listing", json.loads((self.source / ".fdl/config.json").read_bytes()))

    def test_bad_id_and_visibility_fail_before_writing(self):
        host = self.host()
        for values, env in [
            ({"id": "a", "fdl:id": "b"}, {}),
            ({"fdl:undescribed": "show"}, {}),
            ({}, {"FDL_HIDE_UNDESCRIBED": "yes"}),
        ]:
            Path("datapackage.json").write_text(json.dumps(values))
            with patch.dict(os.environ, env), patch.object(build_v2, "binary", return_value="fdl"), self.assertRaises(ValueError):
                build_v2.write_package(host)
            self.assertFalse((self.source / "datapackage.json").exists())
            self.assertFalse((self.source / ".fdl/config.json").exists())

    def test_selected_binary_controls_the_location_of_build_settings(self):
        old = {"name": "a", "fdl:dbt": {"manifest": "target/manifest.json", "sql": True},
               "fdl:publish": {"wrong": {}}, "fdl:ducklake": {"catalog": "wrong.db"}}
        Path("datapackage.json").write_text(json.dumps(old))
        host = self.host()
        for code in (2, 0):
            with (
                self.subTest(code),
                patch.object(build_v2, "binary", return_value="fdl"),
                patch.object(build_v2.subprocess, "run", return_value=subprocess.CompletedProcess([], code)) as run,
            ):
                given, dbt = build_v2.write_package(host)
                run.assert_called_once_with(["fdl", "config", "--help"], capture_output=True)
                self.assertEqual(json.loads((self.source / "datapackage.json").read_text()), given)
                self.assertEqual(dbt, old["fdl:dbt"])
                settings = self.source / ".fdl/config.json"
                if code == 2:
                    self.assertFalse(settings.exists())
                    self.assertEqual(given["fdl:publish"]["remote"]["store"], f"{self.top}/store/")
                    self.assertEqual(given["fdl:dbt"], dbt)
                    self.assertEqual(given["fdl:ducklake"]["catalog"], "metadata.db")
                else:
                    self.assertEqual(given, {"name": "a"})
                    local = json.loads(settings.read_bytes())
                    self.assertEqual(local["hosts"], {"remote": {"url": host.url, "store": host.store}})
                    self.assertEqual(local["ducklake"], {"catalog": "metadata.db", "path": "tables/"})
                    self.assertEqual(local["dbt"], dbt)
                self.assertEqual(json.loads(Path("datapackage.json").read_text()), old)

    def test_dbt_requires_explicit_inputs_and_sql_is_opt_in(self):
        options = build_v2.project_settings.dbt_input
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(options({}))
            os.environ["FDL_DBT_MANIFEST"] = "target/manifest.json"
            self.assertEqual(options({}), {"manifest": "target/manifest.json"})
            os.environ.update(FDL_DBT_SQL="1", FDL_DBT_IMPORT_CONSTRAINTS="1")
            self.assertEqual(options({}), {"manifest": "target/manifest.json", "sql": True, "import_constraints": True})
            os.environ["FDL_DBT_MANIFEST"] = "../outside.json"
            with self.assertRaises(ValueError):
                options({})
            del os.environ["FDL_DBT_MANIFEST"]
            with self.assertRaises(ValueError):
                options({})

    def test_probe_failure_does_not_downgrade(self):
        with patch.object(build_v2.subprocess, "run", return_value=subprocess.CompletedProcess(["fdl"], 1)):
            with self.assertRaises(subprocess.CalledProcessError):
                build_v2.project_settings.supports_config("fdl")

    def test_new_files_beside_published_ones_go_to_the_store(self):
        for name in ("new", "added", "deletes"):
            (self.source / "tables").mkdir(exist_ok=True)
            (self.source / "tables" / name).write_text(name)
        build_v2.move_mixed(
            self.host(),
            {
                "main.new": ["new"],
                "main.mixed": ["published", "deletes", "added"],
                "main.published": ["published"],
            },
        )
        self.assertEqual([p.name for p in (self.source / "tables").iterdir()], ["new"])
        self.assertEqual(sorted(p.name for p in (self.top / "store/tables").iterdir()), ["added", "deletes"])

    def test_index_scan_budget_in_production_and_local_replay(self):
        auth = {"store": "s3://test/prefix/", "region": "auto", "endpoint": "https://example.invalid"}
        with (
            patch.dict(os.environ, {"FDL_TOKEN": "login", "FDL_REPLAY_DATASET": "queria/gov_documents"}, clear=True),
            patch.object(build_v2.publish_v2, "credentials", return_value=auth),
            patch.object(build_v2, "binary", return_value="fdl"),
            patch.object(build_v2.subprocess, "run") as run,
        ):
            remote = build_v2.Host("gov_documents")
            other = build_v2.Host("other")
            self.addCleanup(remote.config.cleanup)
            self.addCleanup(other.config.cleanup)
            os.environ["FDL_V2_STORE"] = str(self.top / "store")
            replay = build_v2.Host("gov_documents_inputs_123_1")
            for release, budget in [("0.55.0", "8192"), ("0.56.0", "8192"), ("0.56.1", "3072")]:
                with patch.object(build_v2, "version", return_value=release):
                    for host in (remote, replay):
                        host.fdl("commit")
                        self.assertEqual(run.call_args.kwargs["env"]["FDL_SCAN_MEMORY_MIB"], budget)
            for host in (remote, replay, other):
                host.fdl("commit")
                env = run.call_args.kwargs["env"]
                if host is other:
                    self.assertEqual(env["FDL_SCAN_MEMORY_MIB"], "3072")
                if host is replay:
                    self.assertNotIn("AWS_CONFIG_FILE", env)
                for command in [("commit", "--meta-only"), ("lock",), ("push",)]:
                    host.fdl(*command)
                    self.assertNotIn("FDL_SCAN_MEMORY_MIB", run.call_args.kwargs["env"])
            del os.environ["FDL_REPLAY_DATASET"]
            replay.fdl("commit")
            self.assertNotIn("FDL_SCAN_MEMORY_MIB", run.call_args.kwargs["env"])

    def test_fdl_gets_credentials_by_itself_except_to_pin(self):
        auth = {"store": "s3://test/prefix/", "region": "auto", "endpoint": "https://example.invalid"}
        with (
            patch.dict(os.environ, {"FDL_TOKEN": "login"}),
            patch.object(build_v2.publish_v2, "credentials", return_value=auth),
            patch.object(build_v2, "binary", return_value="fdl"),
            patch.object(build_v2.subprocess, "run") as run,
        ):
            host = build_v2.Host("a")
            for command in ("lock", "pin", "install", "commit", "push"):
                host.fdl(command)
            config = Path(host.settings["AWS_CONFIG_FILE"]).read_text()
        self.assertIn('"credentials" "queria/a"', config)
        lock, pin, install, *others = [c.kwargs["env"] for c in run.call_args_list]
        self.assertEqual(others[0]["FDL_SCAN_MEMORY_MIB"], "3072")
        for env in (lock, pin, install, others[1]):
            self.assertNotIn("FDL_SCAN_MEMORY_MIB", env)
        for env in (lock, pin, install):
            self.assertFalse({"FDL_TOKEN", "AWS_CONFIG_FILE"} & env.keys())
        for env in others:
            self.assertEqual(env["FDL_TOKEN"], "login")
            self.assertLessEqual(host.settings.items(), env.items())

    def test_tables_that_cannot_be_compared_are_published(self):
        parent = self.top / "parent.json"
        parent.write_text("{}")
        host = Mock(**{"secrets.return_value": []})
        for result, same in ((RuntimeError("Out of Memory Error"), False), ([True], True)):
            with (
                patch.object(build_v2, "PARENT", parent),
                patch.object(build_v2.build, "same_contents", side_effect=result),
                patch("sys.stderr"),
            ):
                self.assertIs(build_v2.same_rows(host, 1), same)

    def test_only_datasets_on_queria(self):
        with patch.dict(os.environ, {"FDL_REMOTE": "https://example.com/a/"}), self.assertRaisesRegex(ValueError, "Not a dataset"):
            build_v2.Host("a")


class CommandsTest(Folder):
    """Commands passed to the wheel CLI."""

    COMMIT = "01912345-6789-7890-aaaa-0123456789ab"

    def setUp(self):
        super().setUp()
        self.write("cities/a/datapackage.json", json.dumps({"name": "a", "fdl:dbt": {"manifest": "target/manifest.json"}}))
        self.write("cities/a/fdl-lock.json", "{}")
        self.write("cities/a/target/manifest.json", json.dumps({"nodes": {}}))
        self.write("models/main/x.fdl.yml", "$schema: https://fdl.queria.io/schemas/table/v1.json\ntable: main.x\n")
        self.enterContext(patch.dict(os.environ, {"FDL_V2_STORE": str(self.top / "store")}))
        self.enterContext(patch.object(build_v2, "binary", return_value="fdl"))
        self.enterContext(patch.object(build_v2.project_settings, "supports_config", return_value=True))
        self.enterContext(patch.object(build_v2.rdf_metadata, "supported", return_value=False))
        self.enterContext(patch("builtins.print"))
        self.commands = []

    def fdl(self, *args):
        self.commands.append(args)
        if args[0] == "commit":
            folder = self.source / ".fdl/commits" / self.COMMIT
            folder.mkdir(parents=True)
            (self.source / ".fdl/HEAD").write_text(self.COMMIT)
            (folder / "datapackage.json").write_text(json.dumps(manifest()))

    def publish(self):
        with (
            patch.object(build_v2.Host, "fdl", lambda _, *args: self.fdl(*args)),
            patch.object(build_v2, "PARENT", self.top / "parent.json"),
        ):
            (self.top / "parent.json").write_text(json.dumps(manifest()))
            build_v2.publish("m", None, True)
        return (self.source / "models/main/x.fdl.yml").read_text()

    END = [
        ("commit", "--to", "remote", "-m", "m", "--meta-only"),
        ("push", "--to", "remote", COMMIT),
        ("publish", "--to", "remote", COMMIT),
    ]

    def test_publish_drops_unused_upstreams_from_the_lock_of_the_build(self):
        noted = {"dependencies": {"poi": {"url": "https://example.com/poi/"}}}
        (self.source / "fdl-lock.json").write_text(json.dumps(noted))
        self.assertIn("schemas/v2/table.json", self.publish())
        self.assertEqual(self.commands, [("lock",), *self.END])
        self.assertEqual(json.loads((self.source / "fdl-lock.json").read_text()), noted)
        self.assertNotIn("fdl:dependencies", json.loads((self.source / "datapackage.json").read_text()))

    def keep_catalog(self, content):
        """Leave the kept catalog and its record as fdl commit does, before the publish."""
        made = self.top / "kept.db"
        with duckdb.connect(str(made)) as db:
            db.execute("CREATE TABLE ducklake_metadata AS SELECT 'data_path' AS key, 'tables/' AS value, NULL::VARCHAR AS scope")
        raw = made.read_bytes()
        kept = self.source / f".fdl/commits/{self.COMMIT}.db"
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_bytes(content or raw)
        return {"commit": self.COMMIT, "catalog": {
            "path": f"commits/{self.COMMIT}.db", "hash": "sha256:" + hashlib.sha256(raw).hexdigest()}}

    def publish_to_queria(self, content=None):
        """What happens to a registered dataset, in order."""
        events = []
        commit, init, upload = self.fdl, build_v2.Host.__init__, build_v2.Host.upload

        def fdl(*args):
            commit(*args)
            events.append(args[0])
            if args[0] == "commit":
                record = self.keep_catalog(content)
                (self.source / ".fdl/commits" / self.COMMIT / "recovery.json").write_text(json.dumps(record))

        def registered(host, name):
            init(host, name)
            host.dataset = "queria/a"

        def put(host, files):
            events.extend(files)
            upload(host, files)

        with (
            patch.object(self, "fdl", fdl),
            patch.object(build_v2.Host, "__init__", registered),
            patch.object(build_v2.Host, "upload", put),
            patch.object(build_v2.publish_v2, "show", lambda *args: events.append("show")),
        ):
            try:
                self.publish()
            finally:
                self.events = events

    def test_the_entry_catalog_is_put_before_the_version_is_registered(self):
        self.publish_to_queria()
        key = f"commits/{self.COMMIT}/metadata.db"
        self.assertEqual([e for e in self.events if e != "lock"], ["commit", "push", key, "publish", "show"])
        store = self.top / "store"
        with duckdb.connect(str(store / key), read_only=True) as db:
            self.assertEqual(db.execute("SELECT value FROM ducklake_metadata").fetchall(), [(f"{store.resolve()}/tables/",)])

    def test_a_changed_kept_catalog_stops_the_publish(self):
        with self.assertRaisesRegex(RuntimeError, "missing or changed"):
            self.publish_to_queria(b"changed")
        self.assertNotIn("publish", self.events)
        self.assertNotIn("show", self.events)

    def test_index_change_during_build_stops_before_upload(self):
        changed = {"fdl:commit": self.COMMIT}
        for reads in ([changed], [None, changed], [None, None, changed]):
            self.commands.clear()
            with self.subTest(reads=reads), patch.object(build_v2.publish_v2, "latest_entry", side_effect=reads):
                with self.assertRaisesRegex(RuntimeError, "changed during build"):
                    self.publish()
                self.assertNotIn("publish", [args[0] for args in self.commands])
                if len(reads) < 3:
                    self.assertNotIn("push", [args[0] for args in self.commands])
            for path in (self.source / ".fdl/HEAD", self.source / ".fdl/commits" / self.COMMIT / "datapackage.json"):
                path.unlink(missing_ok=True)
            folder = self.source / ".fdl/commits" / self.COMMIT
            if folder.exists():
                folder.rmdir()

    def test_fetch_parent_catalog(self):
        with (
            patch.object(build_v2.publish_v2, "restore_latest", return_value=({"fdl:commit": self.COMMIT}, {})),
            patch.object(build_v2.Host, "fdl", side_effect=self.fetch, autospec=True),
            self.assertRaises(StopIteration),
        ):
            build_v2.start()
        self.assertEqual(self.commands, [("ducklake", "fetch", "--to", "remote", self.COMMIT)])

    def fetch(self, _, *args):
        """What follows needs a catalog, so the test ends here."""
        self.commands.append(args)
        raise StopIteration


class CheckTest(Folder):
    def check(self, made, parent=None, meta_only=False, python=frozenset()):
        folder = self.top / "commit"
        folder.mkdir(exist_ok=True)
        (folder / "datapackage.json").write_text(json.dumps(made))
        with patch.object(build_v2.check_description, "is_older", return_value=False):
            build_v2.check(folder, parent, meta_only, python)

    def test_only_tables_of_python_models_may_lose_their_sql(self):
        nodes = {"p": {"resource_type": "model", "schema": "main", "name": "y", "alias": "x", "language": "python"}}
        parent, made = manifest(table("main.x", **{"fdl:sql": "def model(dbt, session): ..."})), manifest(table("main.x"))
        self.check(made, parent, python=build_v2.python_models({"nodes": nodes}))
        with self.assertRaisesRegex(SystemExit, "main.x: lost its SQL"):
            self.check(made, parent)

    def test_metadata_only_cannot_strip_the_last_published_definitions(self):
        before = manifest(**{"fdl:entities": [{"name": "jp.city", "title": "City"}]})
        with self.assertRaisesRegex(RuntimeError, "jp.city"):
            self.check(manifest(**{"fdl:entities": [{"name": "jp.city"}]}), before, meta_only=True)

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
        # Without the files in the manifest, the Iceberg metadata of the commit tells of them.
        del unread["fdl:files"]
        metadata = self.top / "commit/catalog/main.x/metadata/v1.metadata.json"
        metadata.parent.mkdir(parents=True)
        metadata.write_text('{"snapshots": [{"summary": {"total-data-files": "1"}}]}')
        with self.assertRaisesRegex(RuntimeError, "main.x"):
            self.check(manifest(unread | {"type": "table"}))

    def test_a_table_needs_no_files_in_the_manifest(self):
        made = manifest({"name": "main.x", "type": "table"}, {"name": "README.md", "path": "assets/a"})
        self.assertEqual([r["name"] for r in build_v2.tables_of(made)], ["main.x"])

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
        # A local commit can lack the files of its tables.
        made = table("main.x", type="table")
        del made["fdl:files"]
        with self.assertRaisesRegex(SystemExit, "main.x: lost its description"):
            self.check(manifest(made), parent)


if __name__ == "__main__":
    unittest.main()
