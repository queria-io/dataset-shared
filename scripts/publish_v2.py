# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3==1.45.7", "duckdb==1.5.6", "fdl-cli==0.49.0"]
# ///
"""Publish the version that a build put on v1's main as FDL v2 too, on the same data files."""

import hashlib
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID

import describe_v2
import queria_token

QUERIA = "https://queria.io"
EXCHANGE = QUERIA + "/api/oidc/github/r2-credentials"


def credentials(dataset):
    token = queria_token._github_oidc_token(EXCHANGE)
    if not token:
        raise RuntimeError("GitHub OIDC is required to publish FDL v2")
    answer = queria_token._post(EXCHANGE, {"token": token, "dataset": dataset})
    for field in ("access_key_id", "secret_access_key", "session_token"):
        value = answer[field]
        if not value or "\n" in value or "\r" in value:
            raise ValueError("Invalid temporary credentials")
        print("::add-mask::" + value.replace("%", "%25"), flush=True)
    return answer


def show(dataset, commit):
    """Make Queria show the version of v1 or commit of v2, and its readers read it. A push
    to v1's main makes it show v1, so this runs after every build. If it fails, the next
    run sends it again."""
    token = queria_token._github_oidc_token(QUERIA)
    if not token:
        raise RuntimeError("GitHub OIDC is required to show FDL v2 on Queria")
    token = queria_token._post(QUERIA + "/api/oidc/github/token", {"token": token})["token"]
    if not token or "\n" in token or "\r" in token:
        raise ValueError("Invalid temporary token")
    print("::add-mask::" + token.replace("%", "%25"), flush=True)
    request = Request(
        f"{QUERIA}/api/datasets/{dataset}/publish",
        json.dumps({"version_id": commit}).encode(),
        {"Authorization": "Bearer " + token, "Content-Type": "application/json", "User-Agent": "dataset-shared"},
    )
    try:
        with urlopen(request, timeout=120) as answer:
            answer.read()
    except HTTPError as error:
        reason = error.read().decode(errors="replace")
        raise RuntimeError(f"Queria does not show {commit}: {error.code} {reason}") from None


def storage(auth):
    """Read an object of the dataset, download one to a file, or ask for its media type."""
    import boto3

    store = urlsplit(auth["store"])
    if store.scheme != "s3" or not store.netloc or not store.path.strip("/") or not store.path.endswith("/"):
        raise ValueError("Missing dataset prefix")
    client = boto3.client(
        "s3",
        endpoint_url=auth["endpoint"],
        region_name=auth["region"],
        aws_access_key_id=auth["access_key_id"],
        aws_secret_access_key=auth["secret_access_key"],
        aws_session_token=auth["session_token"],
    )

    def read(key):
        """The object's content, None if there is no such object."""
        try:
            obj = client.get_object(Bucket=store.netloc, Key=store.path[1:] + key)
        except client.exceptions.NoSuchKey:
            return None
        return obj["Body"].read()

    def fetch(key, path):
        client.download_file(store.netloc, store.path[1:] + key, str(path))

    def media(key):
        return client.head_object(Bucket=store.netloc, Key=store.path[1:] + key)["ContentType"]

    return read, fetch, media


def latest_entry(name, read):
    """The version with the highest number, which readers get. None before the first one."""
    raw = read("datapackage.json")
    if raw is None:
        return None
    listing = json.loads(raw)
    if listing["name"] != name or not listing["resources"]:
        raise ValueError(f"Expected published versions of {name}")
    entry = max(listing["resources"], key=lambda r: tuple(map(int, r["fdl:version"].split("."))))
    if entry.get("fdl:withdrawn"):
        raise ValueError("The latest version is withdrawn")
    return entry


def restore_parent(root, name, read):
    """Make the latest version on the host the parent of the next commit.

    Returns its entry in the list and its manifest, both None before the first version."""
    entry = latest_entry(name, read)
    if entry is None:
        return None, None
    parent = str(UUID(entry["fdl:commit"]))
    key = f"commits/{parent}.json"
    if key != entry["path"]:
        raise ValueError("Unexpected commit path")
    raw = read(key)
    if entry["hash"] != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise ValueError("Parent checksum mismatch")
    manifest = json.loads(raw)
    if manifest["name"] != name or manifest["fdl:commit"] != parent:
        raise ValueError("Unexpected dataset or commit")
    state = root / ".fdl"
    folder = state / "commits" / parent
    folder.mkdir(parents=True)
    (folder / "datapackage.json").write_bytes(raw)
    (state / "HEAD").write_text(parent + "\n")
    return entry, manifest


def new_id():
    """A UUIDv7. The dataset keeps it for good."""
    value = (time.time_ns() // 1_000_000) << 80 | secrets.randbits(80)
    value = value & ~(0xF << 76) | 7 << 76
    value = value & ~(0x3 << 62) | 0x2 << 62
    return str(UUID(int=value))


def current_v1(remote, version):
    from fdl import repo
    from fdl.stores import open_store

    store = open_store(remote)
    head = repo.head(store, "refs/heads/main")
    if not head or head.id != version:
        raise RuntimeError("main has moved or is not visible yet")
    return store, head


def data_paths(files):
    return {p for f in files for p in (f["path"], (f.get("deletes") or {}).get("path")) if p}


def download(root, tables, fetch):
    """Put the data files of the tables where DuckLake and `fdl commit` read them."""
    files = [f for table in tables for f in table["files"]]
    files += [f["deletes"] for f in files if f.get("deletes")]
    for file in files:
        path = root / "tables" / file["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        fetch("tables/" + file["path"], path)
        if path.stat().st_size != file["bytes"]:
            raise ValueError(f"{file['path']} differs from the published version")


def download_documents(root, files, fetch):
    """Put the documents at their paths in the dataset, next to the written sources."""
    for file in files:
        path = root / file["path"]
        if not path.resolve().is_relative_to(root.resolve()) or path.exists():
            raise ValueError(f"A document cannot be at {file['path']}")
        path.parent.mkdir(parents=True, exist_ok=True)
        fetch("assets/" + file["sha256"], path)
        if hashlib.sha256(path.read_bytes()).hexdigest() != file["sha256"]:
            raise ValueError(f"{file['path']} differs from the published version")


def download_assets(root, catalog, columns, known, fetch, media):
    """Put the files that the asset columns name where `fdl commit` reads them,
    without the `known` ones, which the parent lists."""
    import duckdb

    con = duckdb.connect()
    con.execute("INSTALL ducklake; LOAD ducklake")
    con.execute(f"ATTACH 'ducklake:{catalog}' AS l (READ_ONLY, DATA_PATH '{root}/tables/', OVERRIDE_DATA_PATH true)")
    names = set()
    for *table, column in columns:
        schema, table, column = ('"' + n.replace('"', '""') + '"' for n in (*table, column))
        names |= {sha for (sha,) in con.execute(f"SELECT DISTINCT {column} FROM l.{schema}.{table}").fetchall()}
    con.close()
    folder = root / "data/assets"
    folder.mkdir(parents=True, exist_ok=True)

    def place(sha):
        if not re.fullmatch("[0-9a-f]{64}", sha):
            raise ValueError(f"Not a SHA-256: {sha}")
        extension = mimetypes.guess_extension(media("assets/" + sha).split(";")[0]) or ""
        path = folder / (sha + extension)
        fetch("assets/" + sha, path)
        with path.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != sha:
                raise ValueError(f"assets/{sha} differs from its name")

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(place, sorted(names - known - {None})))


def prepare(root, remote, name, version, parent, fetch, media):
    """Write the sources of the commit: the catalog, the description and the data files
    of the tables that changed. `fdl commit` takes the hashes and profiles of the other
    tables from the parent, and the files that their rows name. The documents are always
    downloaded."""
    from fdl import diff, layout, repo

    store, head = current_v1(remote, version)
    index = diff.indexed(store, head)
    if not index:
        raise ValueError("main lists no tables")
    frozen = root / "metadata.db"
    frozen.write_bytes(store.get(layout.version_metadata(head)))
    repo.check_catalog(frozen, head)
    download(root, [e for t, e in index["tables"].items() if t.startswith("_tabledoc.")], fetch)
    found, views = describe_v2.rows(frozen, root / "tables")
    package, files = describe_v2.convert(found, views)
    if package["name"] != name:
        raise ValueError(f"The description names {package['name']}, not {name}")
    package["fdl:id"] = parent["fdl:id"] if parent else new_id()
    package["fdl:ducklake"] = {"catalog": frozen.name, "path": "tables/"}
    describe_v2.write(root, package, files)
    download_documents(root, found["files"], fetch)

    hidden = {r.get("table") or r.get("schema") for r in files.values() if r.get("hidden")}
    known = {r["name"]: r for r in (parent or {}).get("resources", [])}
    assets = {}
    for row in found["columns"]:
        if row.get("asset"):
            assets.setdefault(f"{row['schema_name']}.{row['table_name']}", []).append(describe_v2.place(row))
    listed = [r for r in known.values() if r.get("fdl:role") == "asset"]
    carried = {table for r in listed for table in r["fdl:about"]}

    def reusable(table, entry):
        before = known.get(table)
        if before is None or data_paths(before.get("fdl:files") or []) != {
            "tables/" + p for p in data_paths(entry["files"])
        }:
            return False
        fields = before.get("schema", {}).get("fields", [])
        columns = {field["name"] for field in fields if field.get("asset")}
        if table in assets and (table not in carried or columns != {column for *_, column in assets[table]}):
            return False
        # Hidden tables have no profile, so one that is now shown needs its data.
        return "fdl:profile" in before or table in hidden or table.split(".")[0] in hidden

    changed = {t: e for t, e in index["tables"].items() if not t.startswith("_tabledoc.") and not reusable(t, e)}
    download(root, changed.values(), fetch)
    columns = [place for table, places in assets.items() if table in changed for place in places]
    if columns:
        download_assets(root, frozen, columns, {r["path"].removeprefix("assets/") for r in listed}, fetch, media)


def publish(root, binary, remote, name, version, auth, read, parent):
    _, head = current_v1(remote, version)
    package = root / "datapackage.json"
    config = json.loads(package.read_bytes())
    config["fdl:publish"] = {"remote": {"url": remote, "store": auth["store"]}}
    package.write_text(json.dumps(config))
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR") if k in os.environ}
    commit = [binary, "commit", "-m", head.message]
    subprocess.run(commit, cwd=root, env=dict(env, FDL_AUTHOR_NAME=head.author["name"]), check=True)
    env = dict(
        env,
        AWS_ACCESS_KEY_ID=auth["access_key_id"],
        AWS_SECRET_ACCESS_KEY=auth["secret_access_key"],
        AWS_SESSION_TOKEN=auth["session_token"],
        AWS_REGION=auth["region"],
        AWS_ENDPOINT_URL=auth["endpoint"],
    )
    subprocess.run([binary, "push"], cwd=root, env=env, check=True)
    current_v1(remote, version)
    if latest_entry(name, read) != parent:
        raise RuntimeError("The v2 versions changed during push")
    # Also run on an unchanged HEAD to repair an interrupted REST config update.
    subprocess.run([binary, "publish"], cwd=root, env=env, check=True)


def main(remote, version, binary):
    dataset = re.fullmatch(r"https://data\.queria\.io/datasets/([a-z0-9_-]+/[a-z0-9_-]+)/", remote)
    if not dataset:
        raise ValueError(f"Not a dataset on Queria: {remote}")
    name = dataset[1].split("/")[1]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        auth = credentials(dataset[1])
        read, fetch, media = storage(auth)
        entry, parent = restore_parent(root, name, read)
        prepare(root, remote, name, version, parent, fetch, media)
        # The first download of a large dataset can outlast the credentials.
        auth = credentials(dataset[1])
        read, *_ = storage(auth)
        publish(root, binary, remote, name, version, auth, read, entry)
        readers = os.environ.get("FDL_V2_READERS")
        if readers == "true":
            show(dataset[1], (root / ".fdl/HEAD").read_text().strip())
        elif readers == "false":
            show(dataset[1], version)


if __name__ == "__main__":
    main(*sys.argv[1:])
