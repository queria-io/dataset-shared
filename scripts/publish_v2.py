# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3==1.45.7", "duckdb==2.0.1", "fdl-cli==0.50.2", "pyyaml>=6,<7"]
# ///
"""Publish the version that a build put on v1's main as FDL v2 too, on the same data files."""

import hashlib
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID

import describe_v2
import check_entities
import rdf_metadata
import manifests
import release_index
import project_settings
import queria_token
import upstreams

QUERIA = "https://queria.io"
EXCHANGE = QUERIA + "/api/oidc/github/r2-credentials"
# What `credential_process` needs from the environment of fdl, which passes it on.
LOGIN = (
    "FDL_NATIVE_BUILD",
    "GITHUB_ACTIONS",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "FDL_TOKEN",
    "QUERIA_TOKEN",
    "FDL_CONFIG",
    "XDG_CONFIG_HOME",
)


def in_actions():
    return os.environ.get("GITHUB_ACTIONS") == "true"


def checked(secret):
    """A secret that Queria answered, masked in the log of a workflow. Nothing else prints it."""
    if not secret or "\n" in secret or "\r" in secret:
        raise ValueError("Queria answered an invalid secret")
    if in_actions():
        print("::add-mask::" + secret.replace("%", "%25"), flush=True)
    return secret


def bearer(token):
    return {"Authorization": "Bearer " + token}


def local_token(dataset):
    """The token that fdl publishes v1 with outside GitHub Actions: FDL_TOKEN, or the one
    that `queria login` stored."""
    if os.environ.get("FDL_NATIVE_BUILD") == "1":
        token = queria_token.token()
        if not token:
            raise RuntimeError("Set QUERIA_TOKEN or FDL_TOKEN for a local Python build")
        return checked(token)
    from fdl.stores import credentials_for

    token = credentials_for(f"https://data.queria.io/datasets/{dataset}/")
    if not token:
        raise RuntimeError("Run `queria login` to publish FDL v2")
    return checked(token)


def credentials(dataset):
    """An hour's credentials for the files of the dataset."""
    if in_actions():
        token = queria_token._github_oidc_token(EXCHANGE)
        if not token:
            raise RuntimeError("GitHub OIDC is required to publish FDL v2")
        answer = queria_token._post(EXCHANGE, {"token": token, "dataset": dataset})
    else:
        url = f"{QUERIA}/api/datasets/{dataset}/store-credentials"
        try:
            answer = queria_token._post(url, {}, bearer(local_token(dataset)))
        except HTTPError as error:
            reason = error.read().decode(errors="replace")
            raise RuntimeError(f"Queria gives no credentials for {dataset}: {error.code} {reason}") from None
    for field in ("access_key_id", "secret_access_key", "session_token"):
        checked(answer[field])
    return answer


def show(dataset, version, **options):
    """Make Queria show the version, a commit of v2 unless the options say otherwise, and
    its readers read it. If it fails, the next run sends it again."""
    if in_actions():
        token = queria_token._github_oidc_token(QUERIA)
        if not token:
            raise RuntimeError("GitHub OIDC is required to show FDL v2 on Queria")
        token = checked(queria_token._post(QUERIA + "/api/oidc/github/token", {"token": token})["token"])
    else:
        token = local_token(dataset)
    request = Request(
        f"{QUERIA}/api/datasets/{dataset}/publish",
        json.dumps({"version_id": version, **options}).encode(),
        {**bearer(token), "Content-Type": "application/json", "User-Agent": "dataset-shared"},
    )
    for wait in (10, 30, None):
        try:
            with urlopen(request, timeout=120) as answer:
                warnings = json.load(answer).get("warnings", [])
            break
        except HTTPError as error:
            reason = error.read().decode(errors="replace")
            # The files are published already, and sending the same version again is safe.
            if error.code < 500 or wait is None:
                raise RuntimeError(f"Queria does not show {version}: {error.code} {reason}") from None
            print(f"Queria answered {error.code}, retry in {wait}s: {' '.join(reason.split())}", flush=True)
            time.sleep(wait)
    for warning in warnings:
        # A line break would end the annotation, and the rest could be read as a command.
        line = " ".join(warning.split())
        print(f"::warning::{line}" if in_actions() else f"warning: {line}")


def client(auth):
    """A client of the store, with the bucket and the folder of the dataset."""
    import boto3
    from botocore.config import Config

    store = urlsplit(auth["store"])
    if store.scheme != "s3" or not store.netloc or not store.path.strip("/") or not store.path.endswith("/"):
        raise ValueError("Missing dataset prefix")
    made = boto3.client(
        "s3",
        endpoint_url=auth["endpoint"],
        region_name=auth["region"],
        aws_access_key_id=auth["access_key_id"],
        aws_secret_access_key=auth["secret_access_key"],
        aws_session_token=auth["session_token"],
        # A large file is read in parts, and R2 answers each part with the SHA-256 of the
        # whole file, which boto3 would compare with the part. The callers check the files.
        config=Config(response_checksum_validation="when_required"),
    )
    return made, store.netloc, store.path[1:]


def storage(auth):
    """Read an object of the dataset, download one to a file, or ask for its media type."""
    s3, bucket, prefix = client(auth)

    def read(key):
        """The object's content, None if there is no such object."""
        try:
            obj = s3.get_object(Bucket=bucket, Key=prefix + key)
        except s3.exceptions.NoSuchKey:
            return None
        return obj["Body"].read()

    def fetch(key, path):
        s3.download_file(bucket, prefix + key, str(path))

    def media(key):
        return s3.head_object(Bucket=bucket, Key=prefix + key)["ContentType"]

    return read, fetch, media


BASE_INDEX = ".fdl/base-index.sha256"


class ReadOnlyStore:
    """Expose only the two object operations used by the FDL history checks."""

    def __init__(self, read):
        self.get = read

    def read(self, key):
        from fdl.store import Object
        data = self.get(key)
        return Object(data) if data is not None else None

    def exists(self, key):
        return self.get(key) is not None


def verify_migration(read, raw, listing):
    """Use the writer's release ledger, not only the public projection, to resume a migration."""
    try:
        from fdl import migration, releases, versions
        from fdl.errors import FdlError
    except ImportError as error:
        raise ValueError("Cannot write mixed history without migration support") from error

    store = ReadOnlyStore(read)
    try:
        versions.reservation(store, listing["id"], listing["name"])
        # current() checks the legacy checkpoint, predecessors, expiration markers
        # and any release already reserved beyond the public list.
        current = releases.current(store)
        if current is None or current.bytes != raw:
            raise ValueError("Published versions changed during verification")
        old = migration.original(json.loads(read(migration.KEY)))
        if old.get("id", listing["id"]) != listing["id"]:
            raise ValueError("Legacy dataset ID mismatch")
        for version in versions.Listed.read(listing):
            if not version.is_active():
                continue
            data = read(version.path)
            if data is None:
                raise ValueError(f"Missing published manifest {version.path}")
            version.verified(data)
    except (KeyError, FdlError) as error:
        raise ValueError(f"Cannot write mixed history: {error}") from error


def latest_entry(name, read, *, detached=False, writing=False, base=None, migrated_id=None):
    """The version with the highest number, which readers get. None before the first one."""
    raw = read("datapackage.json")
    if writing and detached and base is not None:
        marker = base / BASE_INDEX
        if marker.exists() and (raw is None or marker.read_text().strip() != hashlib.sha256(raw).hexdigest()):
            raise RuntimeError("Published versions changed during build")
    return index_entry(name, read, raw, detached=detached, writing=writing, base=base, migrated_id=migrated_id)


def index_entry(name, read, raw, *, detached, writing, base=None, migrated_id=None):
    if raw is None and migrated_id:
        raise ValueError("Missing migrated history")
    if raw is None:
        return None
    listing = json.loads(raw)
    if listing["name"] != name or not listing["resources"]:
        raise ValueError(f"Expected published versions of {name}")
    mixed = release_index.validate_history(listing)
    if writing and migrated_id is not None and (bool(migrated_id) != mixed or (mixed and listing.get("id") != migrated_id)):
        raise ValueError("Expected mixed history matching FDL_MIGRATED_ID")
    if writing and mixed:
        if not detached:
            raise ValueError("Cannot write mixed history with a legacy writer")
        if base is not None and not (base / BASE_INDEX).is_file():
            raise ValueError("Missing base version index checksum")
        verify_migration(read, raw, listing)
    elif writing and detached and "fdl:version" in listing["resources"][0]:
        raise ValueError("Cannot write legacy history without an explicit migration")
    if detached:
        from fdl.versions import Listed
        Listed.read(listing)
    entry = max(listing["resources"], key=release_index.number)
    if writing and not detached and "fdl:version" not in entry:
        raise ValueError("The selected writer cannot resume a named version index")
    if entry.get("fdl:withdrawn"):
        raise ValueError("The latest version is withdrawn")
    if entry.get("fdl:expiring"):
        raise ValueError("The latest version is expiring")
    if entry.get("fdl:expired"):
        raise ValueError("The latest version is expired")
    return entry


def read_manifest(name, entry, read):
    """Read and verify the manifest against its published index entry."""
    commit = str(UUID(entry["fdl:commit"]))
    allowed = manifests.paths(commit)
    if entry["path"] not in (allowed if "fdl:version" in entry else allowed[:1]):
        raise ValueError("Unexpected commit path")
    raw = read(entry["path"])
    if raw is None:
        raise ValueError("Missing parent manifest")
    if entry["hash"] != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise ValueError("Parent checksum mismatch")
    manifest = json.loads(raw)
    if manifest["name"] != name or manifest["fdl:commit"] != commit:
        raise ValueError("Unexpected dataset or commit")
    return manifest, raw


def restore_latest(root, name, read, *, detached=False, migrated_id=None):
    """Make the latest version the last commit here, which is pushed and published
    again if there is nothing to commit.

    Returns its entry in the list and its manifest, both None before the first version."""
    index = read("datapackage.json")
    entry = index_entry(name, read, index, detached=detached, writing=True, migrated_id=migrated_id)
    if entry is None:
        return None, None
    manifest, raw = read_manifest(name, entry, read)
    commit = manifest["fdl:commit"]
    folder = root / ".fdl/commits" / commit
    mixed = detached and release_index.validate_history(json.loads(index))
    if mixed:
        package = json.loads((root / "datapackage.json").read_bytes())
        if package.get("id") != manifest.get("id"):
            raise ValueError("The local dataset ID differs from the migrated history")
    # Validate the recovery record before leaving any local parent behind.
    if detached:
        from fdl import fetch
        recovery = read(fetch.recovery_key(commit))
        if recovery is None:
            raise ValueError("Missing writer recovery record")
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            (Path(tmp) / "recovery.json").write_bytes(recovery)
            restored = json.loads(raw)
            fetch.attach_local(Path(tmp), restored)
            if mixed and "fdl:ducklakeCatalog" not in restored:
                raise ValueError("Missing DuckLake catalog in writer recovery record")
    # FDL checks byte identity before loading the published Iceberg catalog.
    # Do not reserialize the manifest or create a partial local catalog.
    folder.mkdir(parents=True)
    (folder / "datapackage.json").write_bytes(raw)
    if detached:
        (folder / "recovery.json").write_bytes(recovery)
    if mixed:
        (root / BASE_INDEX).write_text(hashlib.sha256(index).hexdigest() + "\n")
    (root / ".fdl/HEAD").write_text(commit + "\n")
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


def download(root, tables, fetch):
    """Put the data files of the tables where DuckDB reads them."""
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


def connect(auth):
    """A DuckDB connection that reads the files of the dataset in the store."""
    import duckdb

    endpoint = urlsplit(auth["endpoint"])
    con = duckdb.connect()
    con.execute("INSTALL ducklake; LOAD ducklake; INSTALL httpfs; LOAD httpfs")
    options = {
        "KEY_ID": auth["access_key_id"],
        "SECRET": auth["secret_access_key"],
        "SESSION_TOKEN": auth["session_token"],
        "REGION": auth["region"],
        "ENDPOINT": endpoint.netloc,
        "USE_SSL": str(endpoint.scheme == "https").lower(),
        "URL_STYLE": "path",
    }
    options = ", ".join(f"{name} '{value.replace("'", "''")}'" for name, value in options.items())
    con.execute(f"CREATE SECRET (TYPE s3, {options})")
    return con


def download_assets(root, con, catalog, data, columns, known, fetch, media):
    """Put the files that the asset columns name where `fdl commit` reads them,
    without the `known` ones, which the latest version lists. `data` is where the data
    files are."""
    con.execute(f"ATTACH 'ducklake:{catalog}' AS l (READ_ONLY, DATA_PATH '{data}', OVERRIDE_DATA_PATH true)")
    names = set()
    for *table, column in columns:
        schema, table, column = ('"' + n.replace('"', '""') + '"' for n in (*table, column))
        names |= {sha for (sha,) in con.execute(f"SELECT DISTINCT {column} FROM l.{schema}.{table}").fetchall()}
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


OWN = ("entities", "queria:entities", "fdl:definitions", "dependencies")


def add_own(root, package, repository):
    """Add what only FDL v2 can describe, which the folder `v2` of the repository has: the
    identifiers and the datasets that define others in `datapackage.json`, and `*.fdl.yml`
    files, such as of relations."""
    own = repository / "v2"
    path = own / "datapackage.json"
    given = json.loads(path.read_bytes()) if path.is_file() else {}
    if other := given.keys() - {"$schema", *OWN}:
        raise ValueError(f"{path} can only have {' and '.join(OWN)}, not {', '.join(sorted(other))}")
    for file in (*own.rglob("*.fdl.yml"), *own.rglob("*.fdl.md")):
        target = root / file.relative_to(repository)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(file.read_bytes())
    return package | {k: v for k, v in given.items() if k in OWN}


def prepare(root, remote, name, version, auth, parent, fetch, media):
    """Write the sources of the commit: the catalog, the description, the documents and
    the files that rows name. The data files stay in the store, where `fdl commit --to`
    reads those that the latest version lacks. Returns the documents of the version."""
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
    package["id"] = manifests.dataset_id(parent) if parent else new_id()
    describe_v2.write(root, add_own(root, package, Path.cwd()), files)
    download_documents(root, found["files"], fetch)

    columns = [describe_v2.place(row) for row in found["columns"] if row.get("asset")]
    if columns:
        listed = (parent or {}).get("resources", [])
        known = {r["path"].removeprefix("assets/") for r in listed if r.get("fdl:role") == "asset"}
        with connect(auth) as con:
            download_assets(root, con, frozen, auth["store"] + "tables/", columns, known, fetch, media)
    return found["files"]


def credential_process(dataset):
    """Print credentials in the form that the AWS CLI and SDKs ask of a `credential_process`."""
    # The masks for the log would break the JSON, and fdl would repeat them in an error.
    with redirect_stdout(io.StringIO()):
        auth = credentials(dataset)
    answer = {
        "Version": 1,
        "AccessKeyId": auth["access_key_id"],
        "SecretAccessKey": auth["secret_access_key"],
        "SessionToken": auth["session_token"],
        "Expiration": auth["expires_at"],
    }
    print(json.dumps(answer))


def aws(folder, dataset, auth):
    """The settings with which fdl gets credentials by itself, and new ones before they expire."""
    command = [sys.executable, str(Path(__file__).resolve()), "credentials", dataset]
    config = folder / "config"
    config.write_text("[default]\ncredential_process = " + " ".join(f'"{part}"' for part in command) + "\n")
    # The person's own AWS settings would come first.
    keys = folder / "credentials"
    keys.touch()
    return {k: os.environ[k] for k in LOGIN if k in os.environ} | {
        "AWS_CONFIG_FILE": str(config),
        "AWS_SHARED_CREDENTIALS_FILE": str(keys),
        "AWS_REGION": auth["region"],
        "AWS_ENDPOINT_URL": auth["endpoint"],
    }


def scan_budget(dataset, writer):
    # Before 0.56.1 the 650M+ composite keys had to fit in one GROUP BY.
    if dataset != "queria/gov_documents":
        return 3072
    parts = writer.split(".")
    if len(parts) == 3 and all(p.isdigit() for p in parts) and tuple(map(int, parts)) >= (0, 56, 1):
        return 3072
    return 8192


def scan_settings(root, *, initial, dataset=None, writer=""):
    """Budget DuckDB buffers and stage a complete remote scan only when it fits."""
    import duckdb

    budget = scan_budget(dataset, writer)
    env = {"FDL_SCAN_MEMORY_MIB": str(budget)}
    catalog = root / "metadata.db"
    if not initial or not catalog.is_file():
        return env

    # Count active data and delete objects. Include hidden and local tables for
    # a conservative estimate. FDL checks complete remote coverage itself.
    try:
        with duckdb.connect(str(catalog), read_only=True) as db:
            size, invalid = db.execute("""
                SELECT sum(file_size_bytes),
                       count(*) FILTER (WHERE file_size_bytes IS NULL OR file_size_bytes < 0)
                FROM (
                    SELECT file_size_bytes FROM ducklake_data_file WHERE end_snapshot IS NULL
                    UNION ALL
                    SELECT file_size_bytes FROM ducklake_delete_file WHERE end_snapshot IS NULL
                )
            """).fetchone()
        if invalid or not size:
            return env
        free = shutil.disk_usage(root).free
    except (duckdb.Error, OSError):
        print("FDL: cannot estimate staging space, scanning from the store")
        return env

    # DuckDB spills beside the working directory. Reserve at least 4 GiB
    # and half the input size on the same filesystem before making a copy.
    required = size + max(4 * 1024**3, (size + 1) // 2)
    if free >= required:
        env["FDL_SCAN_TEMP_DIR"] = str(root.resolve())
    print(f"FDL: scan staging eligible={free >= required}, free={free}, required={required} bytes")
    return env


def publish(root, binary, remote, dataset, name, version, store, parent, documents, settings, *, previous=None):
    """Commit, push and publish what `prepare` wrote. Returns the commit."""
    _, head = current_v1(remote, version)
    package = root / "datapackage.json"
    dbt = root / "target/manifest.json"
    # The only SQL in this generated manifest was already published in v1.
    options = {"manifest": "target/manifest.json", "sql": True} if dbt.is_file() else None
    config = project_settings.write(root, binary, json.loads(package.read_bytes()), remote, store, options)
    plain = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR") if k in os.environ}

    def fdl(*args, **extra):
        subprocess.run([binary, *args], cwd=root, env=plain | settings | extra, check=True)

    # What it reads of the others is public, so it needs no credentials.
    built_from = upstreams.attached("profiles.yml", remote)
    manifest = json.loads(dbt.read_bytes()) if dbt.is_file() else {"nodes": {}}
    used = upstreams.declare(manifest, built_from)
    lock = upstreams.locks(binary)
    if lock:
        config = upstreams.for_cli(binary, check_entities.with_definitions(root, config), used)
        if rdf_metadata.supported(binary):
            config = rdf_metadata.stage(root, config)
        package.write_text(json.dumps(config))
    elif "dependencies" in config:
        raise ValueError("This dataset requires an FDL CLI with unified dependencies")
    if used or config.get(upstreams.DEFINITIONS) or config.get("dependencies"):
        note = [binary, upstreams.install_command(binary) if lock else "pin"]
        upstreams.pin(lambda: subprocess.run(note, cwd=root, env=plain, check=True), package, used, lock)
        if used := {k: v for k, v in used.items() if k in upstreams.pinned(root)}:
            dbt.write_text(json.dumps(manifest))
        package.write_text(json.dumps(upstreams.named(config, used, lock)))
    if lock:
        manifests.name_schemas(root)
    fdl("commit", "--to", "remote", "-m", head.message, FDL_AUTHOR_NAME=head.author["name"],
        **scan_settings(root, initial=not parent))
    commit = (root / ".fdl/HEAD").read_text().strip()
    folder = root / ".fdl/commits" / commit
    manifest = json.loads((folder / "datapackage.json").read_bytes())
    check_entities.check(manifest, config, previous)
    if lock:
        check_entities.check_resolved(manifest)
    if "fdl:ducklakeCatalog" not in manifest:
        raise RuntimeError("The DuckLake catalog is not kept, so metadata.db would not work")

    def read_parent(key):
        read, *_ = storage(credentials(dataset))
        return read(key)

    # The next run finds nothing to commit, so such a version would stay.
    restored = parent and parent["fdl:commit"] == commit
    if unread := manifests.unread(manifest, folder, read_parent if restored else None, remote):
        raise RuntimeError(f"fdl could not read all tables: {', '.join(unread)}")
    # `fdl commit` leaves out a file that nothing describes or links to.
    hashes = {r["name"]: r.get("hash") for r in manifest["resources"]}
    lost = [d["path"] for d in documents if hashes.get(d["path"]) != "sha256:" + d["sha256"]]
    if lost:
        raise RuntimeError(f"The version lacks documents: {', '.join(lost)}")
    fdl("push", "--to", "remote", commit)
    # The first ones can have expired by now.
    read, *_ = storage(credentials(dataset))
    current_v1(remote, version)
    if latest_entry(name, read, writing=True) != parent:
        raise RuntimeError("The v2 versions changed during push")
    # Also run on an unchanged HEAD to repair an interrupted REST config update.
    fdl("publish", "--to", "remote", commit)
    return commit


def main(remote, version, binary):
    dataset = re.fullmatch(r"https://data\.queria\.io/datasets/([a-z0-9_-]+/[a-z0-9_-]+)/", remote)
    if not dataset:
        raise ValueError(f"Not a dataset on Queria: {remote}")
    name = dataset[1].split("/")[1]
    readers = os.environ.get("FDL_V2_READERS")
    # First, so that a failure to publish v2 does not keep readers on it.
    if readers == "v1":
        show(dataset[1], version, catalog_format="ducklake")
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as folder:
        root = Path(tmp)
        auth = credentials(dataset[1])
        read, fetch, media = storage(auth)
        entry, parent = restore_latest(root, name, read)
        documents = prepare(root, remote, name, version, auth, parent, fetch, media)
        settings = aws(Path(folder), dataset[1], auth)
        commit = publish(
            root, binary, remote, dataset[1], name, version, auth["store"], entry, documents, settings, previous=parent
        )
        if readers == "true":
            show(dataset[1], commit)


if __name__ == "__main__":
    if sys.argv[1] == "credentials":
        credential_process(sys.argv[2])
    else:
        main(*sys.argv[1:])
