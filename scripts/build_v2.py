# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3==1.45.7", "duckdb==2.0.1", "fdl-cli==0.50.2", "pyyaml>=6,<7"]
# ///
"""Start a build from the latest FDL v2 version, and publish what the build made.

build-v2.sh runs this for a dataset that is described by datapackage.json and *.fdl.yml.

Usage:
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
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from functools import cache
from pathlib import Path

import check_description
import check_entities
import manifests
import publish_v2
import queria_token
import upstreams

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
        auth = publish_v2.credentials(self.dataset)
        self.store = auth["store"]
        self.config = tempfile.TemporaryDirectory()
        self.settings = publish_v2.aws(Path(self.config.name), self.dataset, auth)
        self.data = self.url

    def read(self, key):
        """The content of a file, None if there is no such file."""
        if self.folder:
            path = self.folder / key
            return path.read_bytes() if path.is_file() else None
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
        if self.dataset and args[0] not in ("lock", "pin"):
            env |= self.settings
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


def package(host):
    """The repository's datapackage.json, with where the build and the host are."""
    given = json.loads(Path("datapackage.json").read_bytes())
    return given | {
        "fdl:ducklake": {"catalog": "metadata.db", "path": "tables/"},
        "fdl:publish": {HOST: {"url": host.url, "store": host.store}},
    }


def write_package(host):
    given = package(host)
    (SOURCE / "datapackage.json").write_text(json.dumps(given, ensure_ascii=False))
    return given


def start():
    from fdl import catalog

    name = json.loads(Path("datapackage.json").read_bytes())["name"]
    host = Host(name)
    tables = (SOURCE / "tables").resolve()
    tables.mkdir(parents=True)
    STATE.mkdir(exist_ok=True)
    write_package(host)
    # Before the build, which reads the versions of now.
    candidates = upstreams.attached("profiles.yml", host.url)
    lock = upstreams.locks(binary())
    upstreams.pin(lambda: host.fdl("lock" if lock else "pin"), SOURCE / "datapackage.json", candidates, lock)
    entry, parent = publish_v2.restore_latest(SOURCE, name, host.read)
    if entry is None:
        catalog.create(WORKING, alias="lake", data_path=f"{tables}/")
        print("nothing is published as FDL v2 yet: starting from an empty catalog")
        return
    host.fdl(*(["ducklake"] if lock else []), "fetch", "--to", HOST, entry["fdl:commit"])
    fetched = SOURCE / "metadata.db"
    catalog.pin_files(fetched, host.data + "tables/")
    catalog.convert(fetched, WORKING, data_path=f"{tables}/")
    fetched.unlink()
    PARENT.write_text(json.dumps(parent))
    print(f"starting from {entry['fdl:version']}")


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


def freeze(host):
    """Convert the build's catalog to the one that fdl commits. Returns its tables."""
    from fdl import catalog

    frozen = SOURCE / "metadata.db"
    catalog.convert(WORKING, frozen, data_path="tables/")
    catalog.set_data_path(frozen, "tables/")
    catalog.unpin_files(frozen, host.data + "tables/")
    if absolute := catalog.absolute_paths(frozen):
        raise RuntimeError(f"{len(absolute)} data files are outside the dataset, such as {absolute[0].path}")
    end_deletes(frozen)
    catalog.fill_column_stats(frozen)
    return catalog.table_files(frozen, catalog.last_snapshot(WORKING))


def end_deletes(frozen):
    """End the delete files of data files that have ended. DuckLake leaves them open when the
    last rows of a data file are deleted, and fdl does not commit a table with such a file."""
    import duckdb

    with duckdb.connect(str(frozen)) as con:
        con.execute(
            "UPDATE ducklake_delete_file AS x SET end_snapshot = greatest(d.end_snapshot, x.begin_snapshot) "
            "FROM ducklake_data_file AS d "
            "WHERE d.data_file_id = x.data_file_id AND x.end_snapshot IS NULL AND d.end_snapshot IS NOT NULL"
        )


def move_mixed(host, tables):
    """fdl reads the files of a table all here or all in the store, so new files of a table
    that also keeps published ones go to the store before the commit."""
    moved = {}
    for table in tables.values():
        files = [*table["files"], *(f["deletes"] for f in table["files"] if f.get("deletes"))]
        here = {f"tables/{f['path']}": SOURCE / "tables" / f["path"] for f in files}
        here = {key: path for key, path in here.items() if path.is_file()}
        if len(here) < len(files):
            moved |= here
    host.upload(moved)


def same_rows(host, since):
    from fdl import catalog

    if os.environ.get("FDL_ALLOW_EMPTY") == "1" or not PARENT.exists():
        return False
    try:
        return catalog.same_contents(
            WORKING, since, data_path=f"{(SOURCE / 'tables').resolve()}/", setup=host.secrets()
        )
    except catalog.CatalogError as error:
        # As fdl commit does: a table too large to compare in memory is published.
        print(f"warning: could not tell whether anything changed ({error}); publishing", file=sys.stderr)
        return False


def check(folder, parent, meta_only, python=frozenset(), read=None, base=None, *, declared=None):
    """Stop before the push if the version would lack something. ``python`` names the tables
    of Python models, which may lose the code that the v1 catalog kept as their SQL."""
    manifest = json.loads((folder / "datapackage.json").read_bytes())
    check_entities.check(manifest, declared, parent)
    if "id" in manifest:
        check_entities.check_resolved(manifest)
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


def publish(message, since, meta_only):
    host = Host(json.loads(Path("datapackage.json").read_bytes())["name"])
    parent = json.loads(PARENT.read_bytes()) if PARENT.exists() else None
    if not meta_only and same_rows(host, since):
        print("the tables hold the same rows as the latest version: keeping its data files")
        meta_only = True
    if meta_only:
        names = [r["name"] for r in tables_of(parent)]
    else:
        tables = freeze(host)
        move_mixed(host, tables)
        names = list(tables)

    copy_sources(SOURCE)
    given = write_package(host)
    python, used = set(), {}
    if dbt := (given.get("fdl:dbt") or {}).get("manifest"):
        published = {r["name"]: r["fdl:sql"] for r in tables_of(parent or {"resources": []}) if r.get("fdl:sql")}
        manifest = complete(json.loads(Path(dbt).read_bytes()), published)
        others = upstreams.pinned(SOURCE)
        upstreams.add_reads(manifest, others)
        used = upstreams.declare(manifest, others)
        python = python_models(manifest)
        (SOURCE / dbt).parent.mkdir(parents=True, exist_ok=True)
        (SOURCE / dbt).write_text(json.dumps(manifest))
    lock = upstreams.locks(binary())
    if lock:
        given = check_entities.with_definitions(SOURCE, given)
    (SOURCE / "datapackage.json").write_text(json.dumps(upstreams.named(given, used, lock), ensure_ascii=False))
    if lock:
        manifests.name_schemas(SOURCE)
        if (SOURCE / upstreams.LOCK).is_file() or given.get(upstreams.DEFINITIONS):
            # Without the datasets that the build turned out not to read.
            host.fdl("lock")
    hide_internal(SOURCE, names)
    assets = Path(os.environ.get("FDL_ASSETS") or "data/assets")
    if assets.is_dir():
        (SOURCE / "data").mkdir(exist_ok=True)
        (SOURCE / "data/assets").symlink_to(assets.resolve())

    host.fdl("commit", "--to", HOST, "-m", message, *(["--meta-only"] if meta_only else []))
    commit = (SOURCE / ".fdl/HEAD").read_text().strip()
    check(SOURCE / ".fdl/commits" / commit, parent, meta_only, python, host.read, host.url, declared=given)
    host.fdl("push", "--to", HOST, commit)
    host.fdl("publish", "--to", HOST, commit)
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
    args = parser.parse_args()
    if args.command == "start":
        start()
    else:
        publish(args.message, args.since, args.meta_only)


if __name__ == "__main__":
    main()
