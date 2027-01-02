"""Publishing as v2 must fail closed without changing a v1 publication."""

import base64
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import botocore.session
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import publish_v2

SCHEMA = "https://fdl.queria.io/schemas/%s.json"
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
SETTINGS = {"AWS_CONFIG_FILE": "config"}


FILES = {"fdl:files": [{"path": "tables/a.parquet"}]}
COMMITTED = {
    "fdl:ducklakeCatalog": {},
    "resources": [
        {"name": "main.a", "fdl:profile": {}} | FILES,
        {"name": "main.raw", "hidden": True} | FILES,
        {"name": "main.empty", "fdl:files": []},
        {"name": "README.md", "hash": "sha256:" + "a" * 64, "fdl:role": "guide"},
    ],
}
DOCUMENTS = [{"path": "README.md", "sha256": "a" * 64}]


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "datapackage.json").write_text('{"name":"shop"}')
        self.enterContext(patch.object(publish_v2.upstreams, "locks", return_value=False))
        self.enterContext(patch.object(publish_v2.upstreams, "install_command", return_value="lock"))
        self.enterContext(patch.object(publish_v2.upstreams, "unified", return_value=False))
        self.enterContext(patch.object(publish_v2.project_settings, "supports_config", return_value=True))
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
        resolve = by_id["version"]
        self.assertIn("github.ref == 'refs/heads/main'", resolve["if"])
        self.assertIn("inputs.city_steps == false", resolve["if"])
        self.assertIn("fdl_versions.py", resolve["run"])
        self.assertEqual(download["if"], "steps.version.outputs.enabled == 'true' && steps.preflight.outputs.skip != 'true'")
        self.assertIn("install-fdl.sh", download["run"])
        self.assertNotIn("continue-on-error", download)
        self.assertEqual(download["env"]["FDL_VERSION"], "${{ steps.version.outputs.version }}")
        self.assertEqual(download["env"]["FDL_SHA256"], "${{ steps.version.outputs.sha256 }}")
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

    def test_outside_actions_the_login_gets_credentials_and_shows_the_commit(self):
        # What `queria login` leaves: a helper that answers fdl with the token.
        config = self.root / "config.toml"
        config.write_text("[credential.\"https://data.queria.io\"]\nhelper = \"echo password=login; :\"\n")
        with (
            patch.dict(os.environ, {"FDL_CONFIG": str(config)}, clear=True),
            patch.object(publish_v2.queria_token, "_github_oidc_token") as oidc,
            patch.object(publish_v2.queria_token, "_post", return_value=AUTH) as post,
            patch.object(publish_v2, "urlopen", return_value=io.BytesIO(b'{"warnings": ["no license"]}')) as opened,
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(publish_v2.credentials("queria/shop"), AUTH)
            publish_v2.show("queria/shop", PARENT)
            post.side_effect = publish_v2.HTTPError("", 403, "", {}, io.BytesIO(b"token_not_accepted"))
            with self.assertRaisesRegex(RuntimeError, "403 token_not_accepted"):
                publish_v2.credentials("queria/shop")
            config.write_text("")
            with self.assertRaisesRegex(RuntimeError, "queria login"):
                publish_v2.credentials("queria/shop")
        oidc.assert_not_called()
        post.assert_called_with(
            "https://queria.io/api/datasets/queria/shop/store-credentials", {}, {"Authorization": "Bearer login"}
        )
        self.assertEqual(opened.call_args.args[0].get_header("Authorization"), "Bearer login")
        # A terminal has no masks, so nothing else may be printed.
        self.assertEqual(output.getvalue(), "warning: no license\n")

    def test_queria_is_told_the_commit_only_if_asked(self):
        for readers in ("", "true"):
            with (
                patch.dict(os.environ, {"FDL_V2_READERS": readers}),
                patch.object(publish_v2, "credentials", return_value=AUTH),
                patch.object(publish_v2, "storage", return_value=(None, None, None)),
                patch.object(publish_v2, "restore_latest", return_value=(None, None)),
                patch.object(publish_v2, "prepare"),
                patch.object(publish_v2, "publish", return_value=PARENT),
                patch.object(publish_v2, "show") as show,
            ):
                publish_v2.main(REMOTE, "version", "fdl")
            self.assertEqual(show.call_args_list, [call("queria/shop", PARENT)] if readers else [])

    def test_readers_go_back_to_v1_even_if_v2_cannot_be_published(self):
        with (
            patch.dict(os.environ, {"FDL_V2_READERS": "v1"}),
            patch.object(publish_v2, "credentials", side_effect=RuntimeError("no v2")),
            patch.object(publish_v2, "local_token", return_value="login"),
            patch.object(publish_v2, "in_actions", return_value=False),
            patch.object(publish_v2, "urlopen", return_value=io.BytesIO(b"{}")) as opened,
            self.assertRaisesRegex(RuntimeError, "no v2"),
        ):
            publish_v2.main(REMOTE, "version", "fdl")
        opened.assert_called_once()
        sent = json.loads(opened.call_args.args[0].data)
        self.assertEqual(sent, {"version_id": "version", "catalog_format": "ducklake"})

    def test_queria_is_told_again_after_a_server_error(self):
        def error(code):
            return publish_v2.HTTPError("", code, "", {}, io.BytesIO(b"error code: 1102"))

        with (
            patch.object(publish_v2, "in_actions", return_value=False),
            patch.object(publish_v2, "local_token", return_value="login"),
            patch.object(publish_v2, "urlopen") as opened,
            patch.object(publish_v2.time, "sleep") as sleep,
        ):
            opened.side_effect = [error(503), io.BytesIO(b"{}")]
            publish_v2.show("queria/shop", PARENT)
            self.assertEqual(opened.call_count, 2)
            opened.side_effect = [error(503) for _ in range(3)]
            with self.assertRaisesRegex(RuntimeError, "503 error code: 1102"):
                publish_v2.show("queria/shop", PARENT)
            self.assertEqual(sleep.call_args_list, [call(10), call(10), call(30)])
            opened.reset_mock()
            opened.side_effect = [error(409)]
            with self.assertRaisesRegex(RuntimeError, "409"):
                publish_v2.show("queria/shop", PARENT)
            opened.assert_called_once()

    def test_queria_shows_the_commit_or_the_build_fails(self):
        with (
            patch.object(publish_v2.queria_token, "_github_oidc_token", return_value="jwt") as oidc,
            patch.object(publish_v2.queria_token, "_post", return_value={"token": "secret"}) as post,
            patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}),
            patch.object(publish_v2, "urlopen") as opened,
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            opened.return_value = io.BytesIO(b'{"ok": true, "warnings": ["no license\\n::error::x"]}')
            publish_v2.show("queria/shop", PARENT)
            refusal = publish_v2.HTTPError("", 409, "", {}, io.BytesIO(b"version_outdated"))
            opened.side_effect = refusal
            with self.assertRaisesRegex(RuntimeError, "409 version_outdated"):
                publish_v2.show("queria/shop", PARENT)
        oidc.assert_called_with("https://queria.io")
        post.assert_called_with("https://queria.io/api/oidc/github/token", {"token": "jwt"})
        self.assertEqual(
            output.getvalue().splitlines()[:2], ["::add-mask::secret", "::warning::no license ::error::x"]
        )
        request = opened.call_args_list[0].args[0]
        self.assertEqual(request.full_url, "https://queria.io/api/datasets/queria/shop/publish")
        self.assertEqual(json.loads(request.data), {"version_id": PARENT})
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")

    def publish(self, run, manifest, documents=()):
        """Publish with an `fdl` that writes the manifest when it commits."""

        def fdl(command, **_):
            if command[1] == "commit":
                self.assertEqual((self.root / ".fdl/HEAD").read_text(), PARENT + "\n")
                path = self.root / ".fdl/commits" / PARENT / "datapackage.json"
                self.assertEqual(path.read_bytes(), self.raw)
                path.write_text(json.dumps(manifest))
                # Later versions of fdl record the files of a table here alone.
                metadata = path.parent / "catalog/main.d/metadata/v1.metadata.json"
                metadata.parent.mkdir(parents=True)
                metadata.write_text('{"snapshots": [{"summary": {"total-data-files": "1"}}]}')

        run.side_effect = fdl
        entry, _ = publish_v2.restore_latest(self.root, "shop", self.read)
        with (
            patch.object(publish_v2, "credentials", return_value=AUTH) as asked,
            patch.object(publish_v2, "storage", return_value=(self.read, None, None)),
        ):
            commit = publish_v2.publish(
                self.root, "fdl", REMOTE, "queria/shop", "shop", "version", AUTH["store"], entry, documents, SETTINGS
            )
        # fdl gets its own. These read what it pushed.
        asked.assert_called_once_with("queria/shop")
        return commit

    def test_legacy_writer_stops_before_resuming_a_named_version(self):
        self.entry["name"] = self.entry.pop("fdl:version")
        with self.assertRaisesRegex(ValueError, "cannot resume"):
            publish_v2.restore_latest(self.root, "shop", self.read)
        self.assertFalse((self.root / ".fdl").exists())

    def test_a_dataset_without_v2_starts_a_new_history(self):
        self.assertEqual(publish_v2.restore_latest(self.root, "shop", lambda _key: None), (None, None))
        self.assertFalse((self.root / ".fdl").exists())
        self.assertRegex(publish_v2.new_id(), "^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")

    def test_only_datasets_on_queria(self):
        for remote in ("https://example.com/datasets/queria/shop/", REMOTE + "../other/"):
            with patch.object(publish_v2, "credentials") as asked, self.assertRaises(ValueError):
                publish_v2.main(remote, "version", "fdl")
            asked.assert_not_called()

    def test_workflow_does_not_fall_back_to_v1_token(self):
        env = {"FDL_TOKEN": "old", "GITHUB_ACTIONS": "true"}
        with patch.dict(os.environ, env, clear=True), self.assertRaises(RuntimeError):
            publish_v2.credentials("queria/shop")

    def test_the_latest_version_is_read_from_either_place(self):
        for path in (f"commits/{PARENT}.json", f"datapackage-{PARENT}.json"):
            with self.subTest(path), tempfile.TemporaryDirectory() as root, patch.dict(self.entry, {"path": path}):
                table = {"name": "main.a", "type": "table"}
                if path.startswith("commits/"):
                    table.update(FILES, path="tables/a.parquet")
                self.raw = json.dumps({"name": "shop", "fdl:commit": PARENT, "resources": [table]}, indent=4).encode() + b"\n"
                self.entry["hash"] = "sha256:" + hashlib.sha256(self.raw).hexdigest()
                entry, _ = publish_v2.restore_latest(Path(root), "shop", self.read)
                folder = Path(root) / ".fdl/commits" / PARENT
                self.assertEqual((folder / "datapackage.json").read_bytes(), self.raw)
                self.assertFalse((folder / "catalog").exists())
                self.assertEqual(entry["path"], path)
                self.assertEqual((Path(root) / ".fdl/HEAD").read_text().strip(), PARENT)

    def test_invalid_parent_never_initializes_a_new_history(self):
        for change in (
            {"hash": "sha256:bad"},
            {"fdl:withdrawn": True},
            {"fdl:expired": "2026-12-29T00:00:00Z"},
            {"path": "../other"},
            {"path": "datapackage-01a2a051-0000-7000-8000-000000000000.json"},
        ):
            with patch.dict(self.entry, change), self.assertRaises(ValueError):
                publish_v2.restore_latest(self.root, "shop", self.read)
        self.raw = json.dumps({"name": "other", "fdl:commit": PARENT}).encode()
        self.entry["hash"] = "sha256:" + hashlib.sha256(self.raw).hexdigest()
        with self.assertRaises(ValueError):
            publish_v2.restore_latest(self.root, "shop", self.read)
        self.assertFalse((self.root / ".fdl").exists())

    @patch.object(publish_v2, "current_v1", return_value=(None, HEAD))
    @patch.object(publish_v2.subprocess, "run")
    def test_entity_loss_stops_before_push(self, run, _check):
        source = self.root / "datapackage.json"
        package = json.loads(source.read_text())
        package["entities"] = [{"name": "jp.city", "pattern": "[0-9]{5}"}]
        source.write_text(json.dumps(package))
        with self.assertRaisesRegex(RuntimeError, "jp.city"):
            self.publish(run, COMMITTED, DOCUMENTS)
        self.assertNotIn("push", [c.args[0][1] for c in run.call_args_list])

    def test_synthetic_dbt_config_is_outside_the_package(self):
        (self.root / "target").mkdir()
        (self.root / "target/manifest.json").write_text('{"nodes": {}}')
        with (
            patch.object(publish_v2.subprocess, "run") as run,
            patch.object(publish_v2, "current_v1", return_value=(None, HEAD)),
        ):
            self.publish(run, COMMITTED, DOCUMENTS)
        self.assertEqual(json.loads((self.root / "datapackage.json").read_bytes()), {"name": "shop"})
        config = json.loads((self.root / ".fdl/config.json").read_bytes())
        self.assertEqual(config["dbt"], {"manifest": "target/manifest.json", "sql": True})
        self.assertEqual(config["ducklake"]["catalog"], "metadata.db")
        self.assertEqual(config["hosts"]["remote"], {"url": REMOTE, "store": AUTH["store"]})

    def test_commits_on_the_latest_version_with_the_settings_for_credentials(self):
        with (
            patch.object(publish_v2.subprocess, "run") as run,
            patch.object(publish_v2, "current_v1", return_value=(None, HEAD)) as check,
            patch.dict(os.environ, {"ACTIONS_ID_TOKEN_REQUEST_TOKEN": "bearer", "AWS_SESSION_TOKEN": "old"}),
        ):
            self.assertEqual(self.publish(run, COMMITTED, DOCUMENTS), PARENT)
        self.assertEqual(check.call_args_list, [call(REMOTE, "version")] * 2)
        calls = run.call_args_list
        commit = ["fdl", "commit", "--to", "remote", "-m", "build"]
        self.assertEqual(
            [c.args[0] for c in calls],
            [commit, ["fdl", "push", "--to", "remote", PARENT], ["fdl", "publish", "--to", "remote", PARENT]],
        )
        self.assertEqual(calls[0].kwargs["env"]["FDL_AUTHOR_NAME"], "bot")
        self.assertEqual(calls[0].kwargs["env"]["FDL_SCAN_MEMORY_MIB"], "3072")
        for c in calls[1:]:
            self.assertNotIn("FDL_SCAN_MEMORY_MIB", c.kwargs["env"])
        for c in calls:
            self.assertEqual(c.kwargs["env"]["AWS_CONFIG_FILE"], "config")
            self.assertNotIn("AWS_SESSION_TOKEN", c.kwargs["env"])
            self.assertTrue(c.kwargs["check"])
        self.assertNotIn("test-secret", (self.root / "datapackage.json").read_text())

    @patch.object(publish_v2, "current_v1", return_value=(None, HEAD))
    @patch.object(publish_v2.subprocess, "run")
    def test_definitions_of_other_datasets_are_pinned_without_credentials(self, run, _check):
        source = self.root / "datapackage.json"
        package = json.loads(source.read_text())
        for lock, command in ((False, "pin"), (True, "lock")):
            run.reset_mock()
            shutil.rmtree(self.root / ".fdl", ignore_errors=True)
            given = {"$schema": SCHEMA % "dataset/v1", "fdl:definitions": {"acme": "https://example.com/acme"}}
            source.write_text(json.dumps(package | given))
            with (
                patch.object(publish_v2.upstreams, "locks", return_value=lock),
                patch.object(publish_v2.project_settings, "supports_config", return_value=lock),
            ):
                self.publish(run, COMMITTED, DOCUMENTS)
            pin, commit, *_ = run.call_args_list
            self.assertEqual((pin.args[0], commit.args[0][1]), (["fdl", command], "commit"))
            named = json.loads(source.read_text())["$schema"]
            self.assertEqual(named, SCHEMA % ("v2/dataset" if lock else "dataset/v1"))
            self.assertFalse({"AWS_CONFIG_FILE", *publish_v2.LOGIN} & pin.kwargs["env"].keys())

    def test_the_tools_of_aws_get_credentials_and_new_ones_before_they_expire(self):
        (self.root / "queria_token.py").write_text(
            "import datetime\n"
            "def _github_oidc_token(audience): return 'jwt'\n"
            "def _post(url, body, headers=None):\n"
            "    until = datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=1)\n"
            "    keys = {'access_key_id': 'id', 'secret_access_key': body['dataset']}\n"
            "    return keys | {'session_token': until.isoformat(), 'expires_at': until.isoformat()}\n"
        )
        scripts = Path(publish_v2.__file__).parent
        for name in ("publish_v2.py", "project_settings.py", "describe_v2.py", "manifests.py", "upstreams.py", "published_snapshot.py", "check_entities.py", "rdf_metadata.py", "release_index.py"):
            (self.root / name).write_bytes((scripts / name).read_bytes())
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="a b")))
        with patch.object(publish_v2, "__file__", str(self.root / "publish_v2.py")):
            settings = publish_v2.aws(folder, "queria/shop", AUTH)
        self.assertEqual(settings["GITHUB_ACTIONS"], "true")
        self.assertNotIn("test-secret", (folder / "config").read_text())
        with patch.dict(os.environ, settings):
            for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE"):
                os.environ.pop(name, None)
            found = botocore.session.get_session().get_credentials()
            first = found.get_frozen_credentials()
            second = found.get_frozen_credentials()
        self.assertEqual((first.access_key, first.secret_key), ("id", "queria/shop"))
        self.assertNotEqual(first.token, second.token)

    def test_an_incomplete_commit_is_not_pushed(self):
        for change, message in (
            ({"fdl:ducklakeCatalog": None}, "not kept"),
            ({"resources": [{"name": "main.b"} | FILES]}, "main.b"),
            ({"resources": [{"name": "main.d", "type": "table"}]}, "main.d"),
            ({"resources": [{"name": "main.c", "hidden": True, "fdl:unchecked": ["key"]} | FILES]}, "main.c"),
            ({"resources": []}, "lacks documents: README.md"),
            ({"resources": [{"name": "README.md", "hash": "sha256:old"}]}, "lacks documents: README.md"),
        ):
            manifest = {k: v for k, v in (COMMITTED | change).items() if v is not None}
            with (
                self.subTest(message),
                tempfile.TemporaryDirectory() as root,
                patch.object(self, "root", Path(root)),
                patch.object(publish_v2.subprocess, "run") as run,
                patch.object(publish_v2, "current_v1", return_value=(None, HEAD)),
            ):
                (self.root / "datapackage.json").write_text('{"name":"shop"}')
                with self.assertRaisesRegex(RuntimeError, message):
                    self.publish(run, manifest, DOCUMENTS)
                self.assertEqual(run.call_count, 1)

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
            documents = publish_v2.prepare(self.root, REMOTE, "shop", "version", AUTH, parent, fetch, None)
        self.assertEqual(documents, files)
        return json.loads((self.root / "datapackage.json").read_text())

    def test_downloads_the_description_and_checks_its_size(self):
        file = {"path": "a/b.parquet", "bytes": 3, "deletes": {"path": "a/d.parquet", "bytes": 3}}
        other = {"path": "b/c.parquet", "bytes": 3}
        content = b"abc"

        def fetch(key, path):
            path.write_bytes(content)
            fetched.append(key)

        fetched = []
        self.prepare({"_tabledoc.a": {"files": [file]}, "main.a": {"files": [other]}}, None, fetch)
        self.assertEqual(fetched, ["tables/a/b.parquet", "tables/a/d.parquet"])
        content = b"ab"
        with self.assertRaisesRegex(ValueError, "differs"):
            self.prepare({"_tabledoc.a": {"files": [file]}, "main.a": {"files": [other]}}, None, fetch)

    def test_the_repository_adds_identifiers_and_relations(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository = Path(tmp)
            package = {"name": "shop"}
            self.assertEqual(publish_v2.add_own(self.root, package, repository), package)
            (repository / "v2/main").mkdir(parents=True)
            entities = [{"name": "acme.customer"}]
            source = repository / "v2/datapackage.json"
            own = {"entities": entities, "fdl:definitions": {"acme": "https://example.com/acme"}}
            source.write_text(json.dumps(own))
            (repository / "v2/main/orders.fdl.yml").write_text("table: main.orders\n")
            (repository / "other.fdl.yml").write_text("table: main.other\n")
            added = publish_v2.add_own(self.root, package, repository)
            self.assertEqual(added, package | own)
            self.assertEqual([p.name for p in self.root.rglob("*.fdl.yml")], ["orders.fdl.yml"])
            source.write_text('{"name": "other"}')
            with self.assertRaisesRegex(ValueError, "not name"):
                publish_v2.add_own(self.root, package, repository)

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
            with duckdb.connect() as con:
                con.execute("LOAD ducklake")
                data = f"{self.root}/tables/"
                publish_v2.download_assets(
                    self.root, con, catalog, data, columns, {shas[1]}, fetch, lambda _key: "image/png"
                )

        download()
        self.assertEqual([p.name for p in (self.root / "data/assets").iterdir()], [shas[0] + ".png"])
        files[f"assets/{shas[0]}"] = b"other"
        with self.assertRaisesRegex(ValueError, "differs"):
            download()

    def test_a_large_file_is_read_in_parts(self):
        content = os.urandom(9 * 1024 * 1024)
        checksum = base64.b64encode(hashlib.sha256(content).digest()).decode()

        class R2(BaseHTTPRequestHandler):
            """Answers every part with the checksum of the whole file, as R2 does."""

            def do_HEAD(self):
                self.answer(200, content)

            def do_GET(self):
                first, last = self.headers["Range"].removeprefix("bytes=").split("-")
                part = content[int(first) : int(last or len(content)) + 1]
                self.answer(206, part, f"bytes {first}-{int(first) + len(part) - 1}/{len(content)}")
                self.wfile.write(part)

            def answer(self, status, part, content_range=None):
                self.send_response(status)
                self.send_header("Content-Length", str(len(part)))
                self.send_header("ETag", '"1"')
                if content_range:
                    self.send_header("Content-Range", content_range)
                if self.headers.get("x-amz-checksum-mode") == "ENABLED":
                    self.send_header("x-amz-checksum-sha256", checksum)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), R2)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        endpoint = f"http://127.0.0.1:{server.server_port}"
        _, fetch, _ = publish_v2.storage({**AUTH, "endpoint": endpoint})
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "photo"
            fetch("assets/photo", path)
            self.assertEqual(path.read_bytes(), content)

    def test_known_files_are_those_of_the_latest_version(self):
        resources = [{"name": "main.photos"}, {"path": "assets/a", "fdl:role": "asset"}, {"path": "assets/b"}]
        column = {"schema_name": "main", "table_name": "photos", "column_name": "photo", "asset": True}
        for parent, known in (
            (None, set()),
            ({"fdl:id": DATASET_ID, "resources": resources}, {"a"}),
            ({"id": DATASET_ID, "resources": resources}, {"a"}),
        ):
            with (
                self.subTest(known),
                patch.object(publish_v2, "connect"),
                patch.object(publish_v2, "download_assets") as download,
            ):
                package = self.prepare({"main.photos": {"files": []}}, parent, None, columns=[column])
                self.assertEqual(download.call_args.args[3], "s3://test/prefix/tables/")
                self.assertEqual(download.call_args.args[5], known)
            if parent:
                self.assertEqual(package["id"], DATASET_ID)
                self.assertNotIn("fdl:id", package)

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
                self.publish(run, COMMITTED)
            self.assertEqual(run.call_count, 2)


class MigratedWriterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from fdl import migration
        except ImportError:
            raise unittest.SkipTest("requires the FDL migration API") from None
        if not hasattr(migration, "check_prefix"):
            raise unittest.SkipTest("requires the FDL migration API")

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.identity = {"name": "shop", "id": DATASET_ID}
        (self.root / "datapackage.json").write_text(json.dumps(self.identity))
        self.commit = "01912345-6789-7890-aaaa-0123456789ac"
        self.recovery = f"commits/{self.commit}/recovery.json"
        self.legacy = json.dumps({"name": "shop", "fdl:id": DATASET_ID, "fdl:commit": PARENT, "resources": []}).encode()
        self.new = json.dumps(self.identity | {"fdl:commit": self.commit, "resources": []}, indent=2).encode()
        old = {"fdl:version": "1.2.1", "fdl:commit": PARENT, "path": f"commits/{PARENT}.json",
               "hash": "sha256:" + hashlib.sha256(self.legacy).hexdigest()}
        self.latest = {"name": "2.0.0", "fdl:commit": self.commit, "path": f"datapackage-{self.commit}.json",
                       "hash": "sha256:" + hashlib.sha256(self.new).hexdigest()}
        before = json.dumps(self.identity | {"resources": [old]})
        listing = self.identity | {"profile": "data-package-catalog",
                                   "$schema": "https://fdl.queria.io/schemas/v2/catalog.json",
                                   "resources": [old, self.latest]}
        checkpoint = {"index": before, "id": DATASET_ID, "sha256": hashlib.sha256(before.encode()).hexdigest(),
                      "first": self.commit, "manifest": hashlib.sha256(self.new).hexdigest()}
        catalog = {"path": f"commits/{self.commit}.db", "hash": "sha256:" + "a" * 64, "bytes": 12}
        self.files = {
            "datapackage.json": json.dumps(listing).encode(),
            "commits/ID": json.dumps(self.identity).encode(),
            "commits/legacy.json": json.dumps(checkpoint).encode(),
            "releases/1.2.1.json": json.dumps(old).encode(),
            "releases/2.0.0.json": json.dumps(self.latest | {"previous": "1.2.1"}).encode(),
            self.recovery: json.dumps({"commit": self.commit, "catalog": catalog}).encode(),
            old["path"]: self.legacy,
            self.latest["path"]: self.new,
        }

    def restore(self):
        return publish_v2.restore_latest(self.root, "shop", self.files.get, detached=True)

    def check_base(self):
        return publish_v2.latest_entry("shop", self.files.get, detached=True, writing=True, base=self.root)

    def test_restore_latest_preserves_manifest_and_checks_the_entire_index(self):
        before = self.files.copy()
        self.assertEqual(self.restore(), (self.latest, json.loads(self.new)))
        folder = self.root / ".fdl/commits" / self.commit
        self.assertEqual((folder / "datapackage.json").read_bytes(), self.new)
        self.assertEqual((folder / "recovery.json").read_bytes(), self.files[self.recovery])
        self.assertEqual((self.root / ".fdl/HEAD").read_text().strip(), self.commit)
        self.assertEqual(self.check_base(), self.latest)
        self.assertEqual(before, self.files)
        self.files["datapackage.json"] += b" "
        with self.assertRaisesRegex(RuntimeError, "changed during build"):
            self.check_base()
        del self.files["datapackage.json"]
        with self.assertRaisesRegex(RuntimeError, "changed during build"):
            self.check_base()

    def test_unverified_history_never_installs_a_parent(self):
        from fdl.errors import FdlError

        for key, change in [
            ("commits/ID", {"id": PARENT}),
            ("commits/legacy.json", {"sha256": "a" * 64}),
            ("commits/legacy.json", {"first": PARENT}),
            ("releases/1.2.1.json", {"hash": "sha256:" + "0" * 64}),
            ("releases/2.0.0.json", {"previous": "1.0.0"}),
            (self.recovery, {"commit": PARENT}),
            (self.recovery, {"commit": self.commit}),
        ]:
            value = json.loads(self.files[key]) | change
            if change == {"commit": self.commit}:
                value.pop("catalog")
            with self.subTest(key=key, change=change), patch.dict(self.files, {key: json.dumps(value).encode()}):
                with self.assertRaises((ValueError, FdlError)):
                    self.restore()
                self.assertFalse((self.root / ".fdl").exists())
        for key in list(self.files):
            if key == "datapackage.json":
                continue
            with self.subTest(missing=key), patch.dict(self.files):
                del self.files[key]
                with self.assertRaises(ValueError):
                    self.restore()
                self.assertFalse((self.root / ".fdl").exists())
        for key in [f"commits/{PARENT}.json", self.latest["path"]]:
            with self.subTest(modified=key), patch.dict(self.files, {key: self.files[key] + b" "}):
                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    self.restore()
                self.assertFalse((self.root / ".fdl").exists())

    def test_build_cannot_resume_another_dataset_or_bypass_the_base(self):
        with self.assertRaisesRegex(ValueError, "Missing base"):
            self.check_base()
        (self.root / "datapackage.json").write_text(json.dumps(self.identity | {"id": PARENT}))
        with self.assertRaisesRegex(ValueError, "local dataset ID"):
            self.restore()
        self.assertFalse((self.root / ".fdl").exists())

    def test_no_implicit_migration_or_legacy_writer(self):
        with self.assertRaisesRegex(ValueError, "Cannot write mixed history"):
            publish_v2.restore_latest(self.root, "shop", self.files.get)
        self.files["datapackage.json"] = json.loads(self.files["commits/legacy.json"])["index"].encode()
        with self.assertRaisesRegex(ValueError, "explicit migration"):
            self.restore()
        self.assertFalse((self.root / ".fdl").exists())


class ScanSettingsTest(unittest.TestCase):
    def test_space_accounts_for_active_data_deletes_and_spill(self):
        import duckdb

        gib = 1024**3
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with duckdb.connect(str(root / "metadata.db")) as db:
                for kind in ("data", "delete"):
                    db.execute(f"CREATE TABLE ducklake_{kind}_file(file_size_bytes BIGINT, end_snapshot BIGINT)")
                db.execute("INSERT INTO ducklake_data_file VALUES (?, NULL), (?, 10)", [38*gib, 99*gib])
                db.execute("INSERT INTO ducklake_delete_file VALUES (?, NULL)", [2*gib])
            memory = {"FDL_SCAN_MEMORY_MIB": "3072"}
            with patch.object(publish_v2.shutil, "disk_usage") as usage:
                self.assertEqual(publish_v2.scan_settings(root, initial=False), memory)
                usage.assert_not_called()
                usage.return_value = SimpleNamespace(free=60*gib - 1)
                self.assertEqual(publish_v2.scan_settings(root, initial=True), memory)
                usage.return_value = SimpleNamespace(free=60*gib)
                self.assertEqual(publish_v2.scan_settings(root, initial=True),
                                 memory | {"FDL_SCAN_TEMP_DIR": str(root.resolve())})
                usage.side_effect = OSError("unavailable")
                self.assertEqual(publish_v2.scan_settings(root, initial=True), memory)

    def test_unknown_size_and_small_volume(self):
        import duckdb

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            catalog = root / "metadata.db"
            with duckdb.connect(str(catalog)) as db:
                for kind in ("data", "delete"):
                    db.execute(f"CREATE TABLE ducklake_{kind}_file(file_size_bytes BIGINT, end_snapshot BIGINT)")
                db.execute("INSERT INTO ducklake_data_file VALUES (100, NULL), (NULL, NULL)")
            self.assertNotIn("FDL_SCAN_TEMP_DIR", publish_v2.scan_settings(root, initial=True))
            with duckdb.connect(str(catalog)) as db:
                db.execute("DELETE FROM ducklake_data_file WHERE file_size_bytes IS NULL")
            with patch.object(publish_v2.shutil, "disk_usage", return_value=SimpleNamespace(free=1024**3)):
                self.assertNotIn("FDL_SCAN_TEMP_DIR", publish_v2.scan_settings(root, initial=True))
