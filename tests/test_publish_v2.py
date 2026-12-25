"""Publishing as v2 must fail closed without changing a v1 publication."""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import publish_v2

PARENT = "01912345-6789-7890-aaaa-0123456789ab"
DATASET_ID = "01a2a051-c728-7ec3-b730-c3caa1105a74"
REMOTE = "https://data.queria.io/datasets/queria/shop/"
HEAD = SimpleNamespace(message="build", author={"name": "bot"})
AUTH = dict(
    access_key_id="test-id",
    secret_access_key="test-secret",
    session_token="test-token",
    region="auto",
    endpoint="https://example.invalid",
    store="s3://test/prefix/",
)


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "datapackage.json").write_text('{"name":"shop"}')
        self.raw = json.dumps({"name": "shop", "fdl:id": DATASET_ID, "fdl:commit": PARENT}).encode()
        self.entry = {
            "path": f"commits/{PARENT}.json",
            "fdl:commit": PARENT,
            "fdl:version": "1.0.1",
            "hash": "sha256:" + hashlib.sha256(self.raw).hexdigest(),
        }

    def read(self, key):
        if key == "datapackage.json":
            return json.dumps({"name": "shop", "resources": [self.entry]}).encode()
        self.assertEqual(key, self.entry["path"])
        return self.raw

    def test_workflow_downloads_v2_only_for_main_of_repositories_that_ask(self):
        steps = yaml.safe_load((ROOT / ".github/workflows/sync.yml").read_text())["jobs"]["sync"]["steps"]
        by_id = {step.get("id"): step for step in steps}
        download = by_id["fdl-v2"]
        self.assertIn("github.ref == 'refs/heads/main'", download["if"])
        self.assertIn("vars.FDL_V2 == 'true'", download["if"])
        self.assertIn("sha256sum -c", download["run"])
        self.assertIs(download["continue-on-error"], True)
        self.assertNotIn("secrets.", str(download))
        self.assertEqual(by_id["build"]["env"]["FDL_V2"], "${{ steps.fdl-v2.outputs.path }}")
        self.assertLess(steps.index(download), steps.index(by_id["build"]))

    def test_oidc_has_its_own_audience_and_masks_credentials(self):
        with (
            patch.object(publish_v2.queria_token, "_github_oidc_token", return_value="jwt") as oidc,
            patch.object(publish_v2.queria_token, "_post", return_value=AUTH) as post,
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(publish_v2.credentials("queria/shop"), AUTH)
        oidc.assert_called_once_with("https://queria.io/api/oidc/github/r2-credentials")
        post.assert_called_once_with(publish_v2.EXCHANGE, {"token": "jwt", "dataset": "queria/shop"})
        self.assertEqual(
            output.getvalue().splitlines(),
            ["::add-mask::test-id", "::add-mask::test-secret", "::add-mask::test-token"],
        )

    def test_queria_is_told_what_to_show_only_if_asked(self):
        def commit(root, *_):
            (root / ".fdl").mkdir()
            (root / ".fdl/HEAD").write_text(PARENT + "\n")

        for readers, shown in (("", None), ("true", PARENT), ("false", "version")):
            with (
                patch.dict(os.environ, {"FDL_V2_READERS": readers}),
                patch.object(publish_v2, "credentials", return_value=AUTH),
                patch.object(publish_v2, "storage", return_value=(None, None, None)),
                patch.object(publish_v2, "restore_parent", return_value=(None, None)),
                patch.object(publish_v2, "prepare"),
                patch.object(publish_v2, "publish", side_effect=commit),
                patch.object(publish_v2, "show") as show,
            ):
                publish_v2.main(REMOTE, "version", "fdl")
            self.assertEqual(show.call_args_list, [call("queria/shop", shown)] if shown else [])

    def test_queria_shows_the_commit_or_the_build_fails(self):
        with (
            patch.object(publish_v2.queria_token, "_github_oidc_token", return_value="jwt") as oidc,
            patch.object(publish_v2.queria_token, "_post", return_value={"token": "secret"}) as post,
            patch.object(publish_v2, "urlopen") as opened,
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            publish_v2.show("queria/shop", PARENT)
            refusal = publish_v2.HTTPError("", 409, "", {}, io.BytesIO(b"version_outdated"))
            opened.side_effect = refusal
            with self.assertRaisesRegex(RuntimeError, "409 version_outdated"):
                publish_v2.show("queria/shop", PARENT)
        oidc.assert_called_with("https://queria.io")
        post.assert_called_with("https://queria.io/api/oidc/github/token", {"token": "jwt"})
        self.assertEqual(output.getvalue().splitlines()[0], "::add-mask::secret")
        request = opened.call_args_list[0].args[0]
        self.assertEqual(request.full_url, "https://queria.io/api/datasets/queria/shop/publish")
        self.assertEqual(json.loads(request.data), {"version_id": PARENT})
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")

    def publish(self):
        entry, _ = publish_v2.restore_parent(self.root, "shop", self.read)
        publish_v2.publish(self.root, "fdl", REMOTE, "shop", "version", AUTH, self.read, entry)

    def test_a_dataset_without_v2_starts_a_new_history(self):
        self.assertEqual(publish_v2.restore_parent(self.root, "shop", lambda _key: None), (None, None))
        self.assertFalse((self.root / ".fdl").exists())
        self.assertRegex(publish_v2.new_id(), "^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")

    def test_only_datasets_on_queria(self):
        for remote in ("https://example.com/datasets/queria/shop/", REMOTE + "../other/"):
            with patch.object(publish_v2, "credentials") as asked, self.assertRaises(ValueError):
                publish_v2.main(remote, "version", "fdl")
            asked.assert_not_called()

    def test_no_fallback_to_v1_token(self):
        with patch.dict(os.environ, {"FDL_TOKEN": "old"}, clear=True), self.assertRaises(RuntimeError):
            publish_v2.credentials("queria/shop")

    def test_invalid_parent_never_initializes_a_new_history(self):
        for change in (
            {"hash": "sha256:bad"},
            {"fdl:withdrawn": True},
            {"path": "../other"},
        ):
            with patch.dict(self.entry, change), self.assertRaises(ValueError):
                publish_v2.restore_parent(self.root, "shop", self.read)
        self.raw = json.dumps({"name": "other", "fdl:commit": PARENT}).encode()
        self.entry["hash"] = "sha256:" + hashlib.sha256(self.raw).hexdigest()
        with self.assertRaises(ValueError):
            publish_v2.restore_parent(self.root, "shop", self.read)
        self.assertFalse((self.root / ".fdl").exists())

    def test_restores_exact_parent_and_limits_credentials_to_storage_commands(self):
        with (
            patch.object(publish_v2.subprocess, "run") as run,
            patch.object(publish_v2, "current_v1", return_value=(None, HEAD)) as check,
            patch.dict(os.environ, {"ACTIONS_ID_TOKEN_REQUEST_TOKEN": "bearer", "AWS_SESSION_TOKEN": "old"}),
        ):
            self.publish()
        self.assertEqual(check.call_args_list, [call(REMOTE, "version")] * 2)
        self.assertEqual((self.root / ".fdl/HEAD").read_text().strip(), PARENT)
        self.assertEqual((self.root / ".fdl/commits" / PARENT / "datapackage.json").read_bytes(), self.raw)
        calls = run.call_args_list
        self.assertEqual([c.args[0][1] for c in calls], ["commit", "push", "publish"])
        self.assertEqual(calls[0].args[0][2:], ["-m", "build"])
        self.assertEqual(calls[0].kwargs["env"]["FDL_AUTHOR_NAME"], "bot")
        for c in calls:
            self.assertNotIn("ACTIONS_ID_TOKEN_REQUEST_TOKEN", c.kwargs["env"])
            self.assertTrue(c.kwargs["check"])
        self.assertNotIn("AWS_SESSION_TOKEN", calls[0].kwargs["env"])
        for c in calls[1:]:
            self.assertEqual(c.kwargs["env"]["AWS_SESSION_TOKEN"], "test-token")
        self.assertNotIn("test-secret", (self.root / "datapackage.json").read_text())

    def test_latest_is_the_highest_number(self):
        old = dict(self.entry, **{"fdl:version": "1.9.0"})
        new = dict(self.entry, **{"fdl:version": "1.10.0"})
        listing = json.dumps({"name": "shop", "resources": [new, old]}).encode()
        self.assertEqual(publish_v2.latest_entry("shop", lambda _key: listing), new)

    def prepare(self, tables, parent, fetch, files=(), columns=()):
        fdl = SimpleNamespace(
            diff=SimpleNamespace(indexed=lambda _store, _head: {"tables": tables}),
            layout=SimpleNamespace(version_metadata=lambda _head: "metadata"),
            repo=SimpleNamespace(check_catalog=lambda _path, _head: None),
        )
        store = SimpleNamespace(get=lambda _key: b"catalog")
        with (
            patch.object(publish_v2, "current_v1", return_value=(store, HEAD)),
            patch.object(publish_v2.describe_v2, "rows", return_value=({"files": files, "columns": columns}, {})),
            patch.object(
                publish_v2.describe_v2,
                "convert",
                return_value=({"name": "shop"}, {"hidden.yml": {"table": "main.hidden", "hidden": True}}),
            ),
            patch.dict(sys.modules, {"fdl": fdl}),
        ):
            publish_v2.prepare(self.root, REMOTE, "shop", "version", parent, fetch, None)
        return json.loads((self.root / "datapackage.json").read_text())

    def test_downloads_data_and_deletes_and_checks_their_size(self):
        file = {"path": "a/b.parquet", "bytes": 3, "deletes": {"path": "a/d.parquet", "bytes": 3}}
        content = b"abc"

        def fetch(key, path):
            path.write_bytes(content)
            fetched.append(key)

        fetched = []
        self.prepare({"main.a": {"files": [file]}}, None, fetch)
        self.assertEqual(fetched, ["tables/a/b.parquet", "tables/a/d.parquet"])
        content = b"ab"
        with self.assertRaisesRegex(ValueError, "differs"):
            self.prepare({"main.a": {"files": [file]}}, None, fetch)

    def test_documents_are_checked_and_stay_in_the_dataset(self):
        def fetch(key, path):
            fetched.append(key)
            path.write_bytes(b"abc")

        fetched = []
        sha = hashlib.sha256(b"abc").hexdigest()
        self.prepare({"main.a": {"files": []}}, None, fetch, [{"path": "docs/a.md", "sha256": sha}])
        self.assertEqual(fetched, ["assets/" + sha])
        self.assertEqual((self.root / "docs/a.md").read_bytes(), b"abc")
        for path, digest, message in (
            ("b.md", "0" * 64, "differs"),
            ("../b.md", sha, "cannot be at"),
            ("/b.md", sha, "cannot be at"),
            ("datapackage.json", sha, "cannot be at"),
        ):
            with self.subTest(path), self.assertRaisesRegex(ValueError, message):
                publish_v2.download_documents(self.root, [{"path": path, "sha256": digest}], fetch)

    def test_reads_a_table_again_if_other_columns_name_files(self):
        files = [{"path": "main/photos/1.parquet", "bytes": 1}]
        parent = {
            "fdl:id": DATASET_ID,
            "resources": [
                {
                    "name": "main.photos",
                    "fdl:files": [{"path": "tables/main/photos/1.parquet"}],
                    "fdl:profile": {"path": "profiles/a.json"},
                    "schema": {"fields": [{"name": "photo", "asset": True}, {"name": "thumbnail"}]},
                },
                {"name": "assets/a", "path": "assets/a", "fdl:role": "asset", "fdl:about": ["main.photos"]},
            ],
        }

        def fetch(_key, path):
            path.write_bytes(b"x")

        for names, asked in ((["photo"], False), (["photo", "thumbnail"], True)):
            columns = [
                {"schema_name": "main", "table_name": "photos", "column_name": name, "asset": True} for name in names
            ]
            with self.subTest(names), patch.object(publish_v2, "download_assets") as download:
                self.prepare({"main.photos": {"files": files}}, parent, fetch, columns=columns)
                self.assertEqual(download.called, asked)

    def test_downloads_the_files_that_rows_name(self):
        def fetch(key, path):
            path.write_bytes(files[key])

        import duckdb

        shas = [hashlib.sha256(text).hexdigest() for text in (b"a", b"b", b"c")]
        files = {f"assets/{sha}": text for sha, text in zip(shas, (b"a", b"b", b"c"))}
        catalog = self.root / "metadata.db"
        with duckdb.connect() as con:
            con.execute("INSTALL ducklake; LOAD ducklake")
            con.execute(f"ATTACH 'ducklake:{catalog}' AS l (DATA_PATH '{self.root}/tables/')")
            rows = ", ".join(f"('{sha}')" for sha in shas[:2])
            con.execute(f'CREATE TABLE l.main.photos AS FROM (VALUES {rows}, (NULL)) t("sha 256")')

        def download():
            columns = [("main", "photos", "sha 256")]
            publish_v2.download_assets(self.root, catalog, columns, {shas[1]}, fetch, lambda _key: "image/png")

        download()
        self.assertEqual([p.name for p in (self.root / "data/assets").iterdir()], [shas[0] + ".png"])
        files[f"assets/{shas[0]}"] = b"other"
        with self.assertRaisesRegex(ValueError, "differs"):
            download()

    def test_downloads_the_description_and_the_tables_that_changed(self):
        def table(path):
            return {"files": [{"path": path, "bytes": 1}]}

        tables = {
            "main.same": table("main/same/1.parquet"),
            "main.hidden": table("main/hidden/1.parquet"),
            "main.shown": table("main/shown/1.parquet"),
            "main.new": table("main/new/2.parquet"),
            "_tabledoc.tables": table("_tabledoc/tables/3.parquet"),
        }
        parent = {
            "fdl:id": DATASET_ID,
            "resources": [
                {
                    "name": "main.same",
                    "fdl:files": [{"path": "tables/main/same/1.parquet"}],
                    "fdl:profile": {"path": "profiles/a.json"},
                },
                {"name": "main.hidden", "fdl:files": [{"path": "tables/main/hidden/1.parquet"}]},
                {"name": "main.shown", "fdl:files": [{"path": "tables/main/shown/1.parquet"}]},
                {"name": "main.new", "fdl:files": [{"path": "tables/main/new/1.parquet"}]},
            ],
        }
        fetched = []

        def fetch(key, path):
            path.write_bytes(b"x")
            fetched.append(key)

        package = self.prepare(tables, parent, fetch)
        self.assertEqual(
            fetched,
            [
                "tables/_tabledoc/tables/3.parquet",
                "tables/main/shown/1.parquet",
                "tables/main/new/2.parquet",
            ],
        )
        self.assertEqual(package["fdl:id"], DATASET_ID)

    def test_concurrent_change_stops_before_publish(self):
        def move(_remote, _version):
            if run.call_count:
                self.entry["fdl:version"] = "2.0.0"
            return None, HEAD

        with (
            patch.object(publish_v2.subprocess, "run") as run,
            patch.object(publish_v2, "current_v1", side_effect=move),
        ):
            with self.assertRaisesRegex(RuntimeError, "changed during push"):
                self.publish()
            self.assertEqual(run.call_count, 2)
