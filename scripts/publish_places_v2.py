# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3==1.45.7", "fdl-cli==0.44.1", "pyyaml>=6,<7"]
# ///
"""Mirror a successful places Sync into the existing FDL v2 dataset."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import queria_token

EXCHANGE = "https://queria.io/api/oidc/github/r2-credentials"
REMOTE = "https://data.queria.io/datasets/queria/places/"
DATASET_ID = "01a2a051-c728-7ec3-b730-c3caa1105a74"


def credentials():
    token = queria_token._github_oidc_token(EXCHANGE)
    if not token:
        raise RuntimeError("GitHub OIDC is required for places v2")
    answer = queria_token._post(EXCHANGE, {"token": token, "dataset": "queria/places"})
    for field in ("access_key_id", "secret_access_key", "session_token"):
        value = answer[field]
        if not value or "\n" in value or "\r" in value:
            raise ValueError("Invalid temporary credentials")
        print("::add-mask::" + value.replace("%", "%25"), flush=True)
    return answer


def storage(auth):
    """Read an object of the dataset, or download one to a file."""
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
        obj = client.get_object(Bucket=store.netloc, Key=store.path[1:] + key)
        return obj["Body"].read()

    def fetch(key, path):
        client.download_file(store.netloc, store.path[1:] + key, str(path))

    return read, fetch

def latest_entry(read):
    """The version with the highest number, which readers get."""
    listing = json.loads(read("datapackage.json"))
    if listing["name"] != "places" or not listing["resources"]:
        raise ValueError("Expected published versions of places")
    entry = max(listing["resources"], key=lambda r: tuple(map(int, r["fdl:version"].split("."))))
    if entry.get("fdl:withdrawn"):
        raise ValueError("Expected a live latest version of places")
    return entry


def restore_parent(root, read):
    entry = latest_entry(read)
    parent = str(UUID(entry["fdl:commit"]))
    key = f"commits/{parent}.json"
    if key != entry["path"]:
        raise ValueError("Unexpected commit path")
    raw = read(key)
    if entry["hash"] != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise ValueError("Parent checksum mismatch")
    manifest = json.loads(raw)
    if manifest["fdl:id"] != DATASET_ID or manifest["fdl:commit"] != parent:
        raise ValueError("Unexpected places identity or commit")
    state = root / ".fdl"
    folder = state / "commits" / parent
    folder.mkdir(parents=True)
    (folder / "datapackage.json").write_bytes(raw)
    (state / "HEAD").write_text(parent + "\n")
    return entry


def current_v1(version):
    from fdl import repo
    from fdl.stores import open_store

    store = open_store(REMOTE)
    head = repo.head(store, "refs/heads/main")
    if not head or head.id != version:
        raise RuntimeError("places main has moved or is not visible yet")
    return store, head


def prepare(root, source, version):
    from fdl import layout, repo

    store, head = current_v1(version)
    # Convert tracked declarations with the manifest built or parsed by Sync.
    with tempfile.TemporaryFile() as archive:
        subprocess.run(
            ["git", "archive", "HEAD", "tabledoc.yml", "dbt_project.yml", "models"],
            stdout=archive,
            check=True,
        )
        archive.seek(0)
        with tarfile.open(fileobj=archive) as files:
            files.extractall(root, filter="data")
    (root / "target").mkdir()
    shutil.copyfile("target/manifest.json", root / "target/manifest.json")
    package = root / "datapackage.json"
    package.write_text(
        json.dumps({"fdl:id": DATASET_ID, "repository": "https://github.com/queria-io/places"})
    )
    subprocess.run([sys.executable, source / "tools/convert_tabledoc.py", root], check=True)
    config = json.loads(package.read_bytes())
    if config["name"] != "places":
        raise ValueError("Expected places")
    frozen = root / "metadata.db"
    frozen.write_bytes(store.get(layout.version_metadata(head)))
    repo.check_catalog(frozen, head)
    config["fdl:ducklake"] = {"catalog": frozen.name, "path": "tables/"}
    package.write_text(json.dumps(config))


def download(root, version, fetch):
    """Put the data files where `fdl commit` reads them for hashes and profiles."""
    from fdl import diff

    store, head = current_v1(version)
    index = diff.indexed(store, head)
    if not index:
        raise ValueError("places main lists no tables")
    files = [f for t in index["tables"].values() for f in t["files"]]
    files += [f["deletes"] for f in files if f.get("deletes")]
    for file in files:
        path = root / "tables" / file["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        fetch("tables/" + file["path"], path)
        if path.stat().st_size != file["bytes"]:
            raise ValueError(f"{file['path']} differs from the published version")


def publish(root, binary, version, auth, read):
    _, head = current_v1(version)
    parent = restore_parent(root, read)
    package = root / "datapackage.json"
    config = json.loads(package.read_bytes())
    config["fdl:publish"] = {"remote": {"url": REMOTE, "store": auth["store"]}}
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
    current_v1(version)
    if latest_entry(read) != parent:
        raise RuntimeError("places v2 changed during push")
    # Also run on an unchanged HEAD to repair an interrupted REST config update.
    subprocess.run([binary, "publish"], cwd=root, env=env, check=True)


def main(version):
    source = Path(".fdl/v2-source").resolve()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        prepare(root, source, version)
        auth = credentials()
        read, fetch = storage(auth)
        download(root, version, fetch)
        publish(root, source / "target/release/fdl", version, auth, read)


if __name__ == "__main__":
    main(sys.argv[1])
