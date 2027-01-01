"""Build the whole package twice on a disposable checkout, then verify the published rows."""

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import UUID, uuid5

import duckdb

import manifests
import publish_v2
from published_files import data_files, qualified
from published_snapshot import published_snapshot
from staging_check import DATA, api, checked_dataset, exchange, require, store_for

TABLES = {
    "calendar": {"calendar.day", "main.raw_holidays", "main.raw_kyureki"},
    "vocabulary": {"terms." + name for name in (
        "data_elements", "entities", "entity_forms", "entity_relations", "identifiers",
        "indicator_sources", "indicators", "kinds", "relation_sources", "relations")},
}
# Only the disposable checkout changes. No change to upstream files or the other models.
REMOVE = {"calendar.day": "date = DATE '2027-12-31'", "terms.data_elements": "name = 'ward'"}


def prepare(root, source, name):
    package = root / "datapackage.json"
    identity = str(uuid5(UUID(manifests.dataset_id(source)), name))
    package.write_text(json.dumps(source | {"name": name, "fdl:id": identity}, ensure_ascii=False))
    # dbt must use the same catalog name for drop_stale and column checks.
    for filename, keys in [("profiles.yml", ("database", "alias")), ("dbt_project.yml", ("+database",))]:
        path = root / filename
        text = path.read_text()
        for key in keys:
            old = f"{key}: {source['name']}\n"
            require(text.count(old) == 1, "Unexpected dbt catalog")
            text = text.replace(old, f"{key}: {name}\n")
        path.write_text(text)
    (root / "shared").symlink_to(Path(__file__).resolve().parents[1], target_is_directory=True)
    return identity


def change(root, package):
    target, = TABLES[package].intersection(REMOVE)
    schema, table = target.split(".")
    path = root / "models" / schema / "mart" / (table + ".sql")
    sql = path.read_text().strip().removesuffix(";")
    if target == "calendar.day":
        require(sql.endswith("from joined"), "Unexpected calendar model")
        updated = sql + "\nwhere not (" + REMOVE[target] + ")"
    else:
        require(sql.endswith("order by position"), "Unexpected ontology model")
        updated = sql.removesuffix("order by position") + "where not (" + REMOVE[target] + ")\norder by position"
    path.write_text(updated + "\n")


def build(binary, root, store, name):
    # Never pass GitHub OIDC, Access or storage credentials to dataset code.
    env = {key: os.environ[key] for key in ("HOME", "PATH", "RUNNER_TEMP", "SSL_CERT_FILE") if key in os.environ}
    env.update(FDL_V2=str(binary), FDL_V2_STORE=str(store), FDL_REMOTE=DATA + name + "/",
               FDL_AUTHOR="GitHub Actions", DBT_SEND_ANONYMOUS_USAGE_STATS="false")
    subprocess.run([binary.parent / "python", "-I", "-c",
                    "from fdl.build import start, freeze, same_contents"], env=env, check=True)
    subprocess.run(["uv", "sync", "--python", "3.13", "--frozen"], cwd=root, env=env, check=True)
    subprocess.run(["bash", "scripts/build.sh"], cwd=root, env=env, check=True, timeout=600)


def snapshot(store, package, name, identity, parent):
    def read(key):
        path = (store / key).resolve()
        require(path.is_relative_to(store), "Bad object path")
        return path.read_bytes()

    entry = publish_v2.latest_entry(name, read)
    commit = str(UUID(entry["fdl:commit"]))
    raw = read(entry["path"])
    require("sha256:" + hashlib.sha256(raw).hexdigest() == entry["hash"], "Bad manifest")
    doc = json.loads(raw)
    require(doc["fdl:commit"] == commit and manifests.dataset_id(doc) == identity
            and doc.get("fdl:parent") == parent and commit != parent and doc["fdl:ducklakeCatalog"],
            "Unexpected version or parent")
    tables = {qualified(t["name"]): t for t in doc["resources"] if manifests.is_table(t)}
    require(tables.keys() == TABLES[package], "Unexpected table set")
    base = DATA + name + "/"
    files = {}
    for table, resource in tables.items():
        # Check the Iceberg manifest independently of the FDL file list.
        _, current = published_snapshot(commit, table, base, read)
        require(int(current["summary"].get("total-delete-files", 0)) == 0, "Unexpected deletes")
        physical = data_files({"name": table}, commit, base, read)
        require({f["path"] for f in physical} == {f["path"] for f in resource["fdl:files"]},
                "Iceberg and package disagree")
        for f in resource["fdl:files"]:
            require("sha256:" + hashlib.sha256(read(f["path"])).hexdigest() == f["hash"], "Bad Parquet")
        files[table] = [str(store / f["path"]) for f in physical]
    return commit, files


def verify(before, after):
    require(before.keys() == after.keys() and len(before.keys() & REMOVE.keys()) == 1, "Wrong tables")
    with duckdb.connect() as db:
        for table, paths in before.items():
            db.read_parquet(paths).create_view("original", replace=True)
            db.read_parquet(after[table]).create_view("updated", replace=True)
            require(db.table("original").columns == db.table("updated").columns
                    and db.table("original").types == db.table("updated").types, "Schema changed: " + table)
            predicate = REMOVE.get(table, "false")
            old = db.table("original").count("*").fetchall()[0][0]
            new = db.table("updated").count("*").fetchall()[0][0]
            diff = db.execute(f"""
                with expected as (select * from original where ({predicate}) is not true)
                select count(*) from ((select * from expected except all select * from updated)
                    union all (select * from updated except all select * from expected))
            """).fetchall()[0][0]
            require(old > 0 and old - new == int(table in REMOVE) and diff == 0, "Wrong delta: " + table)
            print(f"Verified {table}: {old} -> {new}", flush=True)


def transfer(auth, store, restored, previous=None):
    """Publish the FDL folder, checking every object on the way back. Index last."""
    client, bucket, prefix = publish_v2.client(auth)
    read, *_ = publish_v2.storage(auth)
    files = [path for path in store.rglob("*") if path.is_file()]
    require(all(not p.is_symlink() and p.resolve().is_relative_to(store) for p in files), "Unsafe file")

    def copy(path):
        key = path.relative_to(store).as_posix()
        data = path.read_bytes()
        if not previous or not (previous / key).is_file() or (previous / key).read_bytes() != data:
            client.put_object(Bucket=bucket, Key=prefix + key, Body=data)
        received = read(key)
        require(data == received, "R2 object mismatch")
        dest = restored / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(received)

    index = store / "datapackage.json"
    head = store / "commits/HEAD"
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(copy, [p for p in files if p not in (index, head)]))
    copy(head)
    copy(index)
    print(f"Verified {len(files)} R2 objects", flush=True)


def run(binary, root, source, run_id):
    package = source["name"]
    require(package in TABLES and run_id.isdecimal(), "Unexpected full build")
    name = f"{package}_full_{run_id}"
    path = "/datasets/queria/" + name
    require(subprocess.check_output([binary, "--version"], text=True).strip() == "fdl 0.53.0",
            "Full staging check requires FDL 0.53.0")
    identity = prepare(root, source, name)
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp).resolve()
        store = base / "store"
        store.mkdir()
        parent = None
        for step in (1, 2):
            if step == 2:
                change(root, package)
            build(binary, root, store, name)
            commit, files = snapshot(store, package, name, identity, parent)
            if step == 2:
                verify(first, files)
            token = exchange("token")["token"]
            if step == 1:
                row = api("/datasets", {"name": name, "owner": "queria", "visibility": "private"},
                          token, (201,))[1]["dataset"]
                dataset_id = checked_dataset(row, name)
            else:
                row = api(path, token=token)[1]["dataset"]
            require(checked_dataset(row, name) == dataset_id and row["catalog_etag"] == parent,
                    "Unexpected staging dataset or parent")
            auth = exchange("r2-credentials", dataset="queria/" + name)
            store_for(auth, dataset_id)
            restored = base / f"read-{step}"
            transfer(auth, store, restored, base / "read-1" if step == 2 else None)
            received, rows = snapshot(restored, package, name, identity, parent)
            require(received == commit, "Unexpected R2 commit")
            if step == 1:
                first = rows
            else:
                verify(first, rows)
            api(path + "/publish", {"version_id": commit}, token, (200, 201))
            row = api(path, token=token)[1]["dataset"]
            require(checked_dataset(row, name) == dataset_id and row["catalog_etag"] == commit,
                    "Published commit mismatch")
            print(f"Verified {name} step {step}: {commit} ({len(rows)} tables)", flush=True)
            if step == 1:
                # Preserve the verified initial version for comparison. Use the same
                # folder path for the build because DuckLake stores file locations.
                store.rename(base / "built")
                shutil.copytree(restored, store)
            parent = commit
