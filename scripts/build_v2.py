"""Start a build from the latest FDL v2 version, and publish what the build made.

build-v2.sh runs this for a dataset that is described by datapackage.json and *.fdl.yml.

Usage with the wheel interpreter (build-v2.sh sets FDL_NATIVE_BUILD=1):
  build_v2.py start                              make .fdl/work.sqlite, which the build writes to
  build_v2.py publish --since N -m MESSAGE       publish the data and the description
  build_v2.py publish --meta-only -m MESSAGE     publish the description alone

The build writes to a DuckLake catalog in SQLite, as it does with FDL v1: `start` converts
the published catalog to SQLite, and `publish` converts it back. New data files go to
tables/ in the folder FDL_SOURCE. The files that are published already are read over HTTPS.

FDL_SOURCE is the dataset directory that fdl commits. `publish` copies the files of the
repository there and adds what only the build knows, so the repository stays as it is. It
is outside the repository, because fdl leaves out documents that Git ignores.

Environment:
  FDL_SOURCE        an empty folder outside the repository, the same for both commands
  FDL_V2            the path of the fdl v2 binary
  FDL_REMOTE        the URL of the dataset (default: https://data.queria.io/datasets/queria/<name>/)
  FDL_V2_STORE      a folder to publish to instead of Queria, to try a build
  FDL_AUTHOR, FDL_ALLOW_EMPTY, FDL_ALLOW_SHRINK, FDL_ASSETS   as in build-fdl.sh
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from functools import cache
from importlib.metadata import version
from pathlib import Path

import duckdb
from fdl import build, fetch

import check_description
import check_entities
import rdf_metadata
import manifests
import release_index
import project_settings
import publish_v2
import queria_token
import upstreams
import pinned_inputs

DETACHED = hasattr(fetch, "recovery_key")
STATE = Path(".fdl")
#: The dataset directory that fdl commits.
SOURCE = Path(os.environ.get("FDL_SOURCE", "."))
WORKING = STATE / "work.sqlite"
PARENT = STATE / "parent.json"
HOST = "remote"
#: Folders of FDL_SOURCE that hold data, not files of the repository.
DATA = ("tables", "data", ".fdl")


class Host:
    """Where the dataset is published: its folder on Queria, or a folder here."""

    def __init__(self, name):
        self.url = os.environ.get("FDL_REMOTE") or f"https://data.queria.io/datasets/queria/{name}/"
        self.folder = os.environ.get("FDL_V2_STORE")
        if self.folder:
            root = Path(self.folder).resolve()
            root.mkdir(parents=True, exist_ok=True)
            self.folder = root
            self.dataset = None
            self.store = self.data = f"{root}/"
            return
        found = re.fullmatch(r"https://data\.queria\.io/datasets/([a-z0-9_-]+/[a-z0-9_-]+)/", self.url)
        if not found:
            raise ValueError(f"Not a dataset on Queria: {self.url}")
        self.dataset = found[1]
        if writer_id() and self.dataset != f"queria/{name}":
            raise ValueError("Migration target differs from the registered dataset")
        auth = publish_v2.credentials(self.dataset)
        if writer_id():
            if auth.get("fdl_id") and auth["fdl_id"] != writer_id():
                raise ValueError("Migration ID differs from host credentials")
            self.read_remote = publish_v2.storage(auth)[0]
        self.store = auth["store"]
        self.config = tempfile.TemporaryDirectory()
        self.settings = publish_v2.aws(Path(self.config.name), self.dataset, auth)
        self.data = self.url

    def read(self, key):
        """The content of a file, None if there is no such file."""
        if self.folder:
            path = self.folder / key
            return path.read_bytes() if path.is_file() else None
        if writer_id():
            return self.read_remote(key)
        read, *_ = publish_v2.storage(publish_v2.credentials(self.dataset))
        return read(key)

    def upload(self, files):
        """Move files, given as {key: path}, to the store."""
        client = bucket = prefix = None
        if files and not self.folder:
            client, bucket, prefix = publish_v2.client(publish_v2.credentials(self.dataset))
        for key, path in files.items():
            if self.folder:
                (self.folder / key).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, self.folder / key)
            else:
                client.upload_file(str(path), bucket, prefix + key)
            path.unlink()

    def fdl(self, *args):
        env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR") if k in os.environ}
        if os.environ.get("FDL_AUTHOR"):
            env["FDL_AUTHOR_NAME"] = os.environ["FDL_AUTHOR"]
        # What these read is public and on other hosts, so they need no credentials.
        if self.dataset and args[0] not in ("lock", "pin", "install"):
            env |= self.settings
        # Replays use a disposable dataset name and no remote credentials.
        scan_dataset = self.dataset or os.environ.get("FDL_REPLAY_DATASET")
        if scan_dataset and args[0] == "commit" and "--meta-only" not in args:
            env |= publish_v2.scan_settings(
                SOURCE, initial=bool(self.dataset and not PARENT.exists()),
                dataset=scan_dataset, writer=version("fdl-cli"),
            )
            print(f"FDL scan budget: {env['FDL_SCAN_MEMORY_MIB']} MiB per connection", flush=True)
        subprocess.run([binary(), *args], cwd=SOURCE, env=env, check=True)

    def secrets(self):
        """What lets DuckDB read the published files of a private dataset."""
        if self.folder:
            return []
        token = queria_token.token() if publish_v2.in_actions() else publish_v2.local_token(self.dataset)
        if not token:
            return []
        token, scope = (value.replace("'", "''") for value in (token, self.url))
        return [f"CREATE SECRET (TYPE http, BEARER_TOKEN '{token}', SCOPE '{scope}')"]


def binary():
    path = os.environ.get("FDL_V2")
    if not path or not Path(path).is_file():
        sys.exit("FDL_V2 must point to the fdl v2 binary: check the download step and scripts/fdl_versions.json")
    return str(Path(path).resolve())


def write_package(host):
    package = pinned_inputs.for_build(json.loads(Path("datapackage.json").read_bytes()))
    dbt = project_settings.dbt_input(package)
    return project_settings.write(SOURCE, binary(), package, host.url, host.store, dbt, detached=DETACHED), dbt


def lock_dependencies(host):
    host.fdl(upstreams.install_command(binary()) if DETACHED else "lock")


def writer_id():
    return os.environ.get("FDL_MIGRATED_ID", "")


def preparing():
    return bool(os.environ.get("FDL_MIGRATION_SHA256"))


def migration_args():
    return ["host", "migrate", "--to", HOST, "--id", writer_id(),
            "--index-sha256", os.environ["FDL_MIGRATION_SHA256"]]


def review(commit):
    manifest = SOURCE / ".fdl/commits" / commit / "datapackage.json"
    return {"commit": commit, "args": migration_args(), "manifest": hashlib.sha256(manifest.read_bytes()).hexdigest()}


def migration_source(host, name):
    """Validate the legacy host, but never restore a legacy parent into the new project."""
    if not preparing():
        return None
    registered = writer_id()
    expected = os.environ["FDL_MIGRATION_SHA256"]
    from fdl import migration, versions

    if manifests.dataset_id(json.loads(Path("datapackage.json").read_bytes())) != registered:
        raise ValueError("Migration ID differs from the dataset declaration")
    raw = host.read("datapackage.json")
    if not raw or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("Migration index SHA-256 mismatch")
    listing = versions.parse_list(raw)
    release_index.validate_history(listing)
    store = publish_v2.ReadOnlyStore(host.read)
    listed = migration.verify(store, listing, {"name": name, "id": registered})
    current = versions.Listed.latest(listed)
    return current.verified(host.read(current.path))


def attached(host):
    profiles = Path(os.environ.get("DBT_PROFILES_DIR") or ".") / "profiles.yml"
    return upstreams.attached(profiles, host.url)


def start():
    pinned_inputs.guard_repository_lock()
    name = json.loads(Path("datapackage.json").read_bytes())["name"]
    host = Host(name)
    tables = (SOURCE / "tables").resolve()
    tables.mkdir(parents=True)
    STATE.mkdir(exist_ok=True)
    package, _ = write_package(host)
    # Before the build, which reads the versions of now.
    if DETACHED or rdf_metadata.supported(binary()):
        package = rdf_metadata.convert(package, None)
    candidates = attached(host)
    path = SOURCE / "datapackage.json"
    path.write_text(json.dumps(upstreams.for_cli(binary(), package, candidates, detached=DETACHED)))
    upstreams.pin(lambda: lock_dependencies(host), path, candidates, lock=True)
    if migration_source(host, name) is not None:
        build.start(WORKING, data=tables, published=host.data + "tables/", source=None)
        print("rebuilding the full snapshot for an explicit migration")
        return
    entry, parent = publish_v2.restore_latest(SOURCE, name, host.read, detached=DETACHED, migrated_id=writer_id())
    fetched = None
    if entry is not None:
        host.fdl("ducklake", "fetch", "--to", HOST, entry["fdl:commit"])
        fetched = SOURCE / "metadata.db"
    build.start(WORKING, data=tables, published=host.data + "tables/", source=fetched)
    if fetched is None:
        print("nothing is published as FDL v2 yet: starting from an empty catalog")
        return
    fetched.unlink()
    PARENT.write_text(json.dumps(parent))
    print(f"starting from {release_index.version_number(entry)}")


def copy_sources(root):
    """Copy the files of the repository's folder, without those that Git ignores, and what
    links lead to: fdl does not follow links to folders."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], capture_output=True, text=True, check=True
    )
    for name in filter(None, listed.stdout.split("\0")):
        path = Path(name)
        # A name that ends in / is another repository, such as shared/. The versions are those
        # that `start` noted, which the build reads, not those of a lock in the repository.
        if name.endswith("/") or path.parts[0] in (*DATA, "shared", upstreams.LOCK) or not path.exists():
            continue
        # A nested dataset has its own dbt project and descriptions.
        if any((p / "datapackage.json").is_file() for p in path.parents if p.parts):
            continue
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.is_dir():
            shutil.copytree(path, target, dirs_exist_ok=True)
        else:
            shutil.copyfile(path, target)


@cache
def repository():
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True)
    return Path(top.stdout.strip()).resolve()


def in_repository(path):
    """The path of a file from the top of the repository, where a link leads if it is one."""
    return Path(path).resolve().relative_to(repository()).as_posix()


def complete(manifest, published):
    """dbt's manifest with the path of each model in the repository, and with the published
    SQL of the models that this run did not compile."""
    for node in manifest["nodes"].values():
        path = node.get("original_file_path")
        # Not the files of dbt packages, which are in another repository.
        if path and Path(path).exists():
            node["original_file_path"] = in_repository(path)
        name = f"{node.get('schema')}.{node.get('alias') or node.get('name')}"
        if node.get("resource_type") == "model" and not node.get("compiled_code") and name in published:
            node["compiled_code"] = published[name]
    return manifest


def python_models(manifest):
    """The tables that Python models make. They have no SQL, so fdl keeps none for them."""
    return {
        f"{node.get('schema')}.{node.get('alias') or node.get('name')}"
        for node in manifest["nodes"].values()
        if node.get("resource_type") == "model" and node.get("language") == "python"
    }


def tables_of(manifest):
    return [r for r in manifest["resources"] if manifests.is_table(r)]


def local_metadata(root, names, options, manifest, *, selected=None):
    """Write Queria annotations separately from source descriptions and CLI settings."""
    import fdl_files

    hidden = os.environ.get("FDL_HIDE_UNDESCRIBED")
    if hidden is None:
        hidden = "1" if "fdl:undescribed" in fdl_files.package(Path(".")) else "0"
    described = {item["table"].lower() for _, item in fdl_files.files(root) if "table" in item}
    nodes = manifest.get("nodes", {})
    tables = {name.lower(): name for name in names}
    models = {key: tables.get(f"{node.get('schema')}.{node.get('alias') or node.get('name')}".lower())
              for key, node in nodes.items() if node.get("resource_type") == "model"}
    metadata = {name: {} for name in names}
    for key, table in models.items():
        if not table:
            continue
        node = nodes[key]
        if options.get("sql") is True and node.get("language") != "python" and node.get("compiled_code"):
            metadata[table]["queria:sql"] = pinned_inputs.published_sql(node["compiled_code"].strip(), selected or {})
        seen, inputs = {key}, set()
        pending = list(node.get("depends_on", {}).get("nodes", []))
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            if models.get(current):
                inputs.add(models[current])
            else:
                pending.extend(nodes.get(current, {}).get("depends_on", {}).get("nodes", []))
        if inputs:
            metadata[table]["queria:dependsOn"] = sorted(inputs)
    for index, (name, values) in enumerate(sorted(metadata.items())):
        if name.lower() not in described and (hidden == "1" or name.startswith("_")):
            values["queria:hidden"] = True
        if values:
            path = root / "internal" / f"build-{index}.fdl.yml"
            path.parent.mkdir(exist_ok=True)
            with path.open("x") as output:
                json.dump({"table": name, **values}, output, ensure_ascii=False)


def hide_internal(root, names):
    """Hide the tables that the pipelines keep for themselves (a schema that starts with _)
    and that nothing describes."""
    texts = [p.read_text() for p in (*root.rglob("*.fdl.yml"), *root.rglob("*.fdl.md"))]
    described = {t.lower() for text in texts for t in re.findall(r"""^[\s{]*["']?table["']?:\s*["']?([^\s"',]+)""", text, re.M)}
    for name in names:
        if name.startswith("_") and name.lower() not in described:
            path = root / "internal" / f"{name}.fdl.yml"
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps({"table": name, "hidden": True}, ensure_ascii=False))


def move_mixed(host, tables):
    """fdl reads the files of a table all here or all in the store, so new files of a table
    that also keeps published ones go to the store before the commit."""
    moved = {}
    for files in tables.values():
        here = {f"tables/{path}": SOURCE / "tables" / path for path in files}
        here = {key: path for key, path in here.items() if path.is_file()}
        if len(here) < len(files):
            moved |= here
    host.upload(moved)


def same_rows(host, since):
    if os.environ.get("FDL_ALLOW_EMPTY") == "1" or not PARENT.exists():
        return False
    import duckdb
    try:
        return build.same_contents(WORKING, since, data=SOURCE / "tables", setup=host.secrets())
    except (RuntimeError, duckdb.OutOfMemoryException) as error:
        print(f"warning: could not compare the tables ({error}); publishing", file=sys.stderr)
        return False


def check(folder, parent, meta_only, python=frozenset(), read=None, base=None, *, declared=None):
    """Stop before the push if the version would lack something. ``python`` names the tables
    of Python models, which may lose the code that the v1 catalog kept as their SQL."""
    manifest = json.loads((folder / "datapackage.json").read_bytes())
    check_entities.check(manifest, declared, parent)
    if "id" in manifest:
        check_entities.check_resolved(manifest)
    if DETACHED and "fdl:ducklakeCatalog" not in manifest and (folder / "recovery.json").is_file():
        fetch.attach_local(folder, manifest)
    if "fdl:ducklakeCatalog" not in manifest:
        raise RuntimeError("The DuckLake catalog is not kept, so the next build could not start from this version")
    restored = parent and parent.get("fdl:commit") == folder.name
    if not meta_only and (unread := manifests.unread(manifest, folder, read if restored else None, base)):
        raise RuntimeError(f"fdl could not read all tables: {', '.join(unread)}")
    if not parent:
        return
    documents = {r["name"] for r in manifest["resources"]}
    left_out = [
        r["name"]
        for r in parent["resources"]
        if not manifests.is_table(r) and r.get("fdl:role") != "asset" and r["name"] not in documents and (SOURCE / r["name"]).is_file()
    ]
    if left_out:
        raise RuntimeError(f"The version lacks documents that are in the repository: {', '.join(left_out)}")
    built = re.findall(r"^Built-From: ([0-9a-f]{40})$", parent.get("fdl:message") or "", re.M)
    before = check_description.described_in(parent)
    lost = check_description.lost(
        before._replace(sql=before.sql - python),
        check_description.described_in(manifest),
        set(os.environ.get("FDL_ALLOW_SHRINK", "").split()),
        check_description.is_older(built[-1] if built else ""),
    )
    if lost:
        sys.exit("\n".join([*(f"::error::{line}" for line in lost), check_description.HELP]))


def put_entry_catalog(host, commit):
    """Put the DuckLake catalog that Queria serves as metadata.db for this version.

    The catalog kept for the next build has relative data paths, so readers cannot attach it.
    This copy reads the tables from the published URL. Queria serves only a copy that is older
    than the registration of the version, so put it before publish_v2.show and never replace it.
    """
    record = SOURCE / ".fdl/commits" / commit / "recovery.json"
    key = f"commits/{commit}/metadata.db"
    if not record.is_file() or host.read(key) is not None:
        return
    kept = json.loads(record.read_bytes()).get("catalog")
    if kept is None:
        return
    # A version that changes the description alone shares the catalog of an earlier commit.
    local = SOURCE / ".fdl" / kept["path"]
    content = local.read_bytes() if local.is_file() else host.read(kept["path"])
    if content is None or "sha256:" + hashlib.sha256(content).hexdigest() != kept["hash"]:
        raise RuntimeError(f"The DuckLake catalog of {commit} is missing or changed")
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "metadata.db"
        path.write_bytes(content)
        with duckdb.connect(str(path)) as db:
            changed = db.execute(
                "UPDATE ducklake_metadata SET value = ? WHERE key = 'data_path' AND scope IS NULL",
                [host.data + "tables/"],
            ).fetchall()
        if changed != [(1,)]:
            raise RuntimeError("The DuckLake catalog has no data_path")
        host.upload({key: path})


def publish(message, since, meta_only):
    name = json.loads(Path("datapackage.json").read_bytes())["name"]
    host = Host(name)
    parent = json.loads(PARENT.read_bytes()) if PARENT.exists() else None

    legacy = migration_source(host, name)
    if legacy is not None and (parent or meta_only):
        raise ValueError("Migration requires a fresh full snapshot")

    def check_base():
        if legacy is not None:
            return  # host migrate checks the exact index digest under the write lock.
        entry = publish_v2.latest_entry(name, host.read, detached=DETACHED, writing=True, base=SOURCE, migrated_id=writer_id())
        if (entry or {}).get("fdl:commit") != (parent or {}).get("fdl:commit"):
            raise RuntimeError("Published versions changed during build")

    check_base()
    if not meta_only and same_rows(host, since):
        print("the tables hold the same rows as the latest version: keeping its data files")
        meta_only = True
    if meta_only:
        names = [r["name"] for r in tables_of(parent)]
    else:
        tables = build.freeze(WORKING, SOURCE / "metadata.db", published=host.data + "tables/")
        if legacy is not None:
            missing = {table["name"] for table in tables_of(legacy)} - set(tables)
            if missing:
                raise ValueError(f"Incomplete migration snapshot, missing tables: {sorted(missing)}")
            if any(not (SOURCE / "tables" / path).is_file() for files in tables.values() for path in files):
                raise ValueError("Migration requires local files for every table")
        else:
            move_mixed(host, tables)
        names = list(tables)

    copy_sources(SOURCE)
    given, options = write_package(host)
    python, used = set(), {}
    if options:
        dbt = options["manifest"]
        published = {r["name"]: sql for r in tables_of(parent or {"resources": []})
                     if (sql := r.get("queria:sql") or r.get("fdl:sql"))}
        manifest = complete(json.loads(Path(dbt).read_bytes()), published)
        others = upstreams.pinned(SOURCE)
        # A vocabulary pin does not imply a database connection or a table read.
        aliases = attached(host)
        others = {name: url for name, url in others.items() if name in aliases}
        upstreams.add_reads(manifest, others)
        used = upstreams.declare(manifest, others)
        python = python_models(manifest)
        (SOURCE / dbt).parent.mkdir(parents=True, exist_ok=True)
        (SOURCE / dbt).write_text(json.dumps(manifest))
    given = upstreams.for_cli(binary(), check_entities.with_definitions(SOURCE, given), used, detached=DETACHED)
    if DETACHED or rdf_metadata.supported(binary()):
        given = rdf_metadata.stage(SOURCE, given, detached=DETACHED)
    (SOURCE / "datapackage.json").write_text(json.dumps(upstreams.named(given, used, lock=True), ensure_ascii=False))
    manifests.name_schemas(SOURCE)
    if (SOURCE / upstreams.LOCK).is_file() or given.get(upstreams.DEFINITIONS) or given.get("dependencies"):
        # Without the datasets that the build turned out not to read.
        lock_dependencies(host)
    selected = {}
    if (pinned_inputs.folder() / "selection.json").is_file():
        selected = pinned_inputs.check_lock(SOURCE, materialized=True)
    if DETACHED:
        local_metadata(SOURCE, names, options or {}, manifest if options else {}, selected=selected)
    else:
        hide_internal(SOURCE, names)
    assets = Path(os.environ.get("FDL_ASSETS") or "data/assets")
    if assets.is_dir():
        (SOURCE / "data").mkdir(exist_ok=True)
        (SOURCE / "data/assets").symlink_to(assets.resolve())

    # --to makes the CLI load the latest remote snapshot as a parent. A migration
    # starts a complete, independent snapshot from local files instead.
    destination = [] if legacy is not None else ["--to", HOST]
    host.fdl("commit", *(["--profile"] if DETACHED else []), *destination, "-m", message,
             *(["--meta-only"] if meta_only else []))
    commit = (SOURCE / ".fdl/HEAD").read_text().strip()
    check(SOURCE / ".fdl/commits" / commit, legacy or parent, meta_only, python, host.read, host.url, declared=given)
    if legacy is not None:
        host.fdl(*migration_args())
        (SOURCE / ".fdl/migration-check.json").write_text(json.dumps(review(commit)))
        print(f"Prepared migration commit {commit}")
        return
    check_base()
    host.fdl("push", "--to", HOST, commit)
    put_entry_catalog(host, commit)
    check_base()
    host.fdl("publish", "--to", HOST, commit)
    if host.dataset:
        publish_v2.show(host.dataset, commit)


def apply_migration(commit):
    """Publish only a reviewed snapshot. A retry must not move Queria back to an older release."""
    name = json.loads(Path("datapackage.json").read_bytes())["name"]
    host = Host(name)
    if not preparing() or manifests.dataset_id(json.loads(Path("datapackage.json").read_bytes())) != writer_id() or not DETACHED:
        raise ValueError("Expected a migration digest, registered ID and migration-capable CLI")
    if not os.environ.get("FDL_SOURCE") or (SOURCE / ".fdl/HEAD").read_text().strip() != commit:
        raise ValueError("Review the prepared HEAD first")
    config = json.loads((SOURCE / ".fdl/config.json").read_bytes())
    if config["hosts"] != {HOST: {"url": host.url, "store": host.store}}:
        raise ValueError("Migration target changed")
    package = json.loads((SOURCE / "datapackage.json").read_bytes())
    if package["name"] != name or package["id"] != writer_id():
        raise ValueError("Migration identity changed")
    if json.loads((SOURCE / ".fdl/migration-check.json").read_bytes()) != review(commit):
        raise ValueError("Migration parameters changed since inspection")
    host.fdl(*migration_args(), "--yes")
    latest = publish_v2.latest_entry(name, host.read, detached=True, writing=True, migrated_id=writer_id())
    if latest["fdl:commit"] != commit:
        raise RuntimeError("Migration commit is no longer the latest version")
    put_entry_catalog(host, commit)
    if host.dataset:
        publish_v2.show(host.dataset, commit)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("start")
    made = commands.add_parser("publish")
    made.add_argument("-m", "--message", required=True)
    data = made.add_mutually_exclusive_group(required=True)
    data.add_argument("--since", type=int)
    data.add_argument("--meta-only", action="store_true")
    migrate = commands.add_parser("migrate")
    migrate.add_argument("--commit", required=True)
    migrate.add_argument("--yes", action="store_true", required=True)
    args = parser.parse_args()
    if writer_id() or preparing():
        if not DETACHED or not writer_id() or os.environ.get("FDL_CREATE"):
            parser.error("Migration requires the new CLI, FDL_MIGRATED_ID and no FDL_CREATE")
        if manifests.dataset_id(json.loads(Path("datapackage.json").read_bytes())) != writer_id():
            parser.error("Migration ID differs from the dataset declaration")
    if DETACHED and not os.environ.get("FDL_V2_STORE") and not writer_id():
        parser.error("This CLI requires an isolated local FDL_V2_STORE")
    os.environ["FDL_NATIVE_BUILD"] = "1"
    if args.command == "migrate":
        apply_migration(args.commit)
    elif args.command == "start":
        start()
    else:
        publish(args.message, args.since, args.meta_only)


if __name__ == "__main__":
    main()
