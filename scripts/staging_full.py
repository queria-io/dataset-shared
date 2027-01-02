"""Check the initial build and updates on a disposable checkout, then verify the published rows."""

import hashlib
import json
import os
import re
import time
from urllib.request import urlopen
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import UUID, uuid5

import fdl_versions
import manifests
import publish_v2
from staging_check import DATA, api, checked_dataset, exchange, require, store_for

TABLES = {
    "area_stats": {
        "buildings.residential_buildings_by_small_area",
        "land_price.commercial_price_estimates_by_mesh_250m",
        "land_price.price_by_small_area_annual",
        "land_price.residential_trade_price_estimates_by_town"},
    "gov_documents": {
        "search.document_budget_projects",
        "search.documents",
        "search.page_bigrams",
        "search.page_laws",
        "search.page_statistics",
        "search.pages"},
    "deflator": {"deflator.price_index", "deflator.series"},
    "area_classification": {"general.classes", "general.models", "general.small_areas"},
    "world_area_profile": {"profile.indicators_by_small_area", "profile.small_area_features"},
    "lg_code": {"main.raw_lg_code", "main.raw_lg_code_ward", "main.mart_lg_code"},
    "jla": {"ndc9.classes", "ndc9.index_terms", "ndc9.relations", "ndc9.subject_headings"},
    "zipcode": {"addresses.postal_codes"},
    "imi": {"vocabulary.terms", "vocabulary.source_files", "vocabulary.class_properties"},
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
    package.write_text(json.dumps(manifests.canonical_id(source) | {"name": name, "id": identity}, ensure_ascii=False))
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


def fixture(root, package):
    if package == "vocabulary":
        return root.parent / "data_elements.csv"
    # Freeze the holiday feed across repeated builds in this disposable checkout.
    url = "https://www8.cao.go.jp/chosei/shukujitsu/syukujitsu.csv"
    path = root / "holidays-input.csv"
    with urlopen(url, timeout=60) as response:
        path.write_bytes(response.read())
    main = root / "main.py"
    require(main.read_text().count(url) == 1, "Unexpected holiday input")
    main.write_text(main.read_text().replace(url, path.as_uri()))
    return path


def change_input(path, package):
    data = path.read_bytes()
    key = b"1955/1/1," if package == "calendar" else b"city_code,"
    require(data.count(b"\n" + key) == 1, "Unexpected source row")
    path.write_bytes(data.replace(b"\n" + key, b"\n" + key + b"TEST-", 1))


def build(binary, root, store, name, expected=None, *, metadata=False, inputs=None):
    # Never pass GitHub OIDC, Access or storage credentials to dataset code.
    env = {key: os.environ[key] for key in ("HOME", "PATH", "RUNNER_TEMP", "SSL_CERT_FILE") if key in os.environ}
    env.update(FDL_V2=str(binary), FDL_V2_STORE=str(store), FDL_REMOTE=DATA + name + "/",
               FDL_AUTHOR="GitHub Actions", DBT_SEND_ANONYMOUS_USAGE_STATS="false")
    if expected != set():
        subprocess.run([binary.parent / "python", "-I", "-c",
                        "from fdl.build import start, freeze, same_contents"], env=env, check=True)
    subprocess.run(["uv", "sync", "--python", "3.13", "--frozen"], cwd=root, env=env, check=True)
    if inputs:
        env.update(inputs)
    else:
        env["FDL_DBT_STATE_DIR"] = str(store.parent / "dbt-state")
    start = time.monotonic()
    limits = {"queria-io/dataset-area-stats": 2400, "queria-io/dataset-gov-documents": 3900}
    timeout = limits.get(os.getenv("GITHUB_REPOSITORY"), 600)
    if os.getenv("GITHUB_REPOSITORY") == "queria-io/dataset-gov-documents":
        env["FDL_REPLAY_DATASET"] = "queria/gov_documents"
    result = subprocess.run(["bash", "scripts/build.sh"], cwd=root, env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    print(result.stdout, flush=True)
    result.check_returncode()
    if env.get("FDL_REPLAY_DATASET") and not metadata and expected != set():
        writer = subprocess.check_output(
            [binary.parent / "python", "-I", "-c", "from importlib.metadata import version; print(version('fdl-cli'))"],
            env=env, text=True,
        ).strip()
        budget = publish_v2.scan_budget(env["FDL_REPLAY_DATASET"], writer)
        require(f"FDL scan budget: {budget} MiB per connection" in result.stdout, "Missing publication scan limit")
    if expected is not None:
        actual = re.findall(r"START sql table model (\S+)", result.stdout)
        require(sorted(actual) == sorted(expected), "Unexpected materializations")
        skipped = "dbt and FDL skipped:" in result.stdout
        require(skipped == (not expected and not metadata), "Unexpected early exit")
        if skipped:
            require("Running with dbt=" not in result.stdout and not (root / ".fdl/work.sqlite").exists(),
                    "The unchanged build ran dbt or restored the catalog")
        print(f"Verified build: {actual}, skipped={skipped}, {time.monotonic()-start:.3f}s", flush=True)


def snapshot(store, package, name, identity, parent):
    from published_files import iceberg_files, qualified

    def read(key):
        path = (store / key).resolve()
        require(path.is_relative_to(store), "Bad object path")
        return path.read_bytes()

    entry = publish_v2.latest_entry(name, read)
    commit = str(UUID(entry["fdl:commit"]))
    doc, _ = publish_v2.read_manifest(name, entry, read)
    require(doc["fdl:commit"] == commit and manifests.dataset_id(doc) == identity
            and doc.get("fdl:parent") == parent and commit != parent and doc["fdl:ducklakeCatalog"],
            "Unexpected version or parent")
    tables = {qualified(t["name"]): t for t in doc["resources"] if manifests.is_table(t)}
    require(tables.keys() == TABLES[package], "Unexpected table set")
    if package == "gov_documents":
        index = tables["search.page_bigrams"]
        pk = index.get("schema", {}).get("primaryKey") or index.get("primary_key")
        require(pk == ["page_id", "gram"] and not index.get("fdl:unchecked"),
                "Expected a checked (page_id, gram) primary key")
    base = DATA + name + "/"
    files = {}
    for table, resource in tables.items():
        physical = iceberg_files(table, commit, base, read, allow_deletes=False)
        legacy = {}
        if "fdl:files" in resource:
            for f in resource["fdl:files"]:
                require(not f.get("deletes"), "Unexpected deletes")
                require(f["path"] not in legacy, "Duplicate file")
                legacy[f["path"]] = f["hash"]
            require(legacy.keys() == {f["path"] for f in physical}, "Iceberg and package disagree")
        for f in physical:
            key = f["path"]
            # Older catalogs only recorded the checksum in the package.
            expected = legacy.get(key, f["hash"])
            require(f["hash"] is None or f["hash"] == expected, "Iceberg checksum mismatch")
            require(expected and "sha256:" + hashlib.sha256(read(key)).hexdigest() == expected, "Bad Parquet")
        files[table] = [str(store / f["path"]) for f in physical]
    return commit, files


INPUT_COLUMNS = {
    "calendar.day": ("date = DATE '1955-01-01'", "holiday_name"),
    "main.raw_holidays": ("date = DATE '1955-01-01'", "holiday_name"),
    "terms.data_elements": ("name = 'city_code'", "title"),
}


def verify(before, after, input_change=False):
    require(before.keys() == after.keys() and len(before.keys() & REMOVE.keys()) == 1, "Wrong tables")
    import duckdb

    with duckdb.connect() as db:
        for table, paths in before.items():
            db.read_parquet(paths).create_view("original", replace=True)
            db.read_parquet(after[table]).create_view("updated", replace=True)
            require(db.table("original").columns == db.table("updated").columns
                    and db.table("original").types == db.table("updated").types, "Schema changed: " + table)
            predicate = REMOVE.get(table, "false")
            expected = f"select * from original where ({predicate}) is not true"
            if input_change:
                expected = "select * from original"
                if table in INPUT_COLUMNS:
                    cond, column = INPUT_COLUMNS[table]
                    require(db.sql(f"select count(*) from original where {cond}").fetchall() == [(1,)],
                            "Missing source row")
                    expected = (f"select * replace (case when {cond} then 'TEST-' || {column} "
                                f"else {column} end as {column}) from original")
            old = db.table("original").count("*").fetchall()[0][0]
            new = db.table("updated").count("*").fetchall()[0][0]
            diff = db.execute(f"""
                with expected as ({expected})
                select count(*) from ((select * from expected except all select * from updated)
                    union all (select * from updated except all select * from expected))
            """).fetchall()[0][0]
            require(old > 0 and old - new == int(not input_change and table in REMOVE) and diff == 0, "Wrong delta: " + table)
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


def edit_title(root):
    path = root / "datapackage.json"
    source = json.loads(path.read_bytes())
    source["title"]["ja"] += "（説明更新）"
    path.write_text(json.dumps(source, ensure_ascii=False))


def verify_cached(binary, root, name, cache, store):
    """Mirror the publication pointers and the verified manifest. No write credentials go to the build."""
    path = "/datasets/queria/" + name
    token = exchange("token")["token"]
    row = api(path, token=token)[1]["dataset"]
    dataset_id = checked_dataset(row, name)
    commit = str(UUID(row["catalog_etag"]))
    state = hashlib.sha256(name.encode()).hexdigest() + ".json"
    saved = (cache / state).read_bytes()
    require(json.loads(saved)["commit"] == commit, "Cached version is not the published version")
    auth = exchange("r2-credentials", dataset="queria/" + name)
    store_for(auth, dataset_id)
    read, *_ = publish_v2.storage(auth)
    (store / "commits").mkdir()
    for key in ("datapackage.json", "commits/HEAD"):
        (store / key).write_bytes(read(key))
    entry = publish_v2.latest_entry(name, lambda key: (store / key).read_bytes())
    require(entry and entry["fdl:commit"] == commit, "Wrong published version")
    manifest, raw = publish_v2.read_manifest(name, entry, read)
    (store / entry["path"]).write_bytes(raw)
    head = str(UUID((store / "commits/HEAD").read_text().strip()))
    require(head != commit and manifest["fdl:ducklakeCatalog"]["path"] == f"commits/{head}.db",
            "Expected a metadata-only version")
    local = store.parent / "dbt-state"
    local.mkdir()
    (local / state).write_bytes(saved)
    require(not (root / ".fdl").exists(), "Expected a fresh checkout")
    build(binary, root, store, name, set())
    after = api(path, token=token)[1]["dataset"]
    require(checked_dataset(after, name) == dataset_id and after["catalog_etag"] == commit
            and read("commits/HEAD").decode().strip() == head, "Published commit changed")
    print(f"Verified restored cache: {name} at {commit}, catalog {head}, no publish", flush=True)


def run(binary, root, source, run_id):
    package = source["name"]
    require(package in TABLES and run_id.isdecimal(), "Unexpected full build")
    mode = os.getenv("STG_DBT_CACHE_RUN", "")
    replay = mode not in ("", "seed")
    if replay:
        require(re.fullmatch("[0-9]+", mode) and mode != run_id, "Expected a different staging run ID")
    name = f"{package}_full_{mode if replay else run_id}"
    path = "/datasets/queria/" + name
    if not replay:
        version = fdl_versions.resolve(fdl_versions.load(), os.environ, [], staging=True)["version"]
        require(subprocess.check_output([binary, "--version"], text=True).strip() == f"fdl {version}",
                f"Full staging check requires FDL {version}")
    identity = prepare(root, source, name)
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp).resolve()
        store = base / "store"
        store.mkdir()
        parent = None
        selective = "FDL_DBT_PREPARE=1" in (root / "scripts/build.sh").read_text()
        if mode:
            require(selective, "Missing input preparation hook")
            cache = Path(os.environ["RUNNER_TEMP"]) / "staging-dbt-state"
            if replay:
                edit_title(root)
                return verify_cached(binary, root, name, cache, store)
        if selective and not mode:
            source_file = fixture(root, package)
        steps = (1, 2, 3) if selective else (1, 2)
        for step in steps:
            expected = TABLES[package]
            metadata = mode == "seed" and step == 2
            if metadata:
                edit_title(root)
                expected = set()
            elif step == 2:
                change(root, package)
                expected = expected.intersection(REMOVE)
            if step == 3:
                change_input(source_file, package)
                expected = expected.intersection(INPUT_COLUMNS)
            build(binary, root, store, name, expected if selective else None, metadata=metadata)
            commit, files = snapshot(store, package, name, identity, parent)
            if metadata:
                require((store / "commits/HEAD").read_text().strip() == parent, "Catalog advanced")
            elif parent:
                verify(previous, files, step == 3)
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
            transfer(auth, store, restored, base / f"read-{step-1}" if parent else None)
            received, rows = snapshot(restored, package, name, identity, parent)
            require(received == commit, "Unexpected R2 commit")
            if metadata:
                require({k: [Path(p).relative_to(restored) for p in v] for k, v in rows.items()} ==
                        {k: [Path(p).relative_to(base / "read-1") for p in v] for k, v in previous.items()},
                        "Metadata update replaced data files")
            elif parent:
                verify(previous, rows, step == 3)
            previous = rows
            api(path + "/publish", {"version_id": commit}, token, (200, 201))
            row = api(path, token=token)[1]["dataset"]
            require(checked_dataset(row, name) == dataset_id and row["catalog_etag"] == commit,
                    "Published commit mismatch")
            print(f"Verified {name} step {step}: {commit} ({len(rows)} tables)", flush=True)
            if metadata:
                state = hashlib.sha256(name.encode()).hexdigest() + ".json"
                saved = (base / "dbt-state" / state).read_bytes()
                require(json.loads(saved)["commit"] == commit, "Unexpected seed commit")
                cache.mkdir()
                (cache / state).write_bytes(saved)
                return
            if step != steps[-1] or selective:
                # Preserve the verified initial version for comparison. Use the same
                # folder path for the build because DuckLake stores file locations.
                store.rename(base / f"built-{step}")
                shutil.copytree(restored, store)
            if selective and not mode:
                # A fresh runner only receives the cached hashes and published files.
                shutil.rmtree(root / ".fdl")
                build(binary, root, store, name, set())
                require(snapshot(store, package, name, identity, parent)[0] == commit,
                        "Unchanged build modified the commit")
            parent = commit
