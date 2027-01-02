# /// script
# requires-python = ">=3.13"
# dependencies = ["duckdb==2.0.1", "fastavro==1.12.1"]
# ///
"""Compare the version of a dataset that v1 readers get with the one that FDL v2 readers get.

Usage:
  uv run scripts/compare_v2.py <name>...

It reads what is published, without a token. v1 is read as DuckLake and v2 through its Iceberg
catalog. For each visible table it compares the columns with their types, the rows and the data
files. Exit codes: 0 all the same, 1 something differs, 2 a dataset could not be read.
"""

import hashlib
import json
import re
import sys
from urllib.request import Request, urlopen
from uuid import UUID

import duckdb

from manifests import dataset_id, is_table, paths
from release_index import inactive, number, validate_history, version_number
from published_files import data_files, qualified

ROOT = "https://data.queria.io/datasets/queria"
AGENT = "dataset-shared-compare"
# The types that Iceberg lacks, and what they are in v2.
TYPES = {"TINYINT": "INTEGER", "SMALLINT": "INTEGER", "UTINYINT": "INTEGER", "USMALLINT": "INTEGER"}
TYPES |= {"UINTEGER": "BIGINT", "JSON": "VARCHAR"}
SHOWN = 6


def get(url):
    with urlopen(Request(url, headers={"User-Agent": AGENT}), timeout=60) as answer:
        return answer.read()


def connect():
    con = duckdb.connect(config={"custom_user_agent": AGENT})
    for extension in ("httpfs", "ducklake", "iceberg"):
        con.execute(f"INSTALL {extension}; LOAD {extension}")
    return con


def in_iceberg(kind):
    kind = re.sub(r"\b\w+\b", lambda word: TYPES.get(word[0], word[0]), kind)
    # Iceberg names the coordinate system that a geometry has by default.
    return re.sub(r"\bGEOMETRY\b(?!\()", "GEOMETRY('OGC:CRS84')", kind)


def tables(con, catalog):
    """The columns with their types and the number of rows, for each table. v2 has no views,
    so a view has no rows here and differs."""
    found = {}
    listed = con.execute(
        """SELECT schema_name, table_name, false FROM duckdb_tables()
        WHERE database_name = $1 AND schema_name[1] <> '_'
        UNION ALL SELECT schema_name, view_name, true FROM duckdb_views()
        WHERE database_name = $1 AND schema_name[1] <> '_' AND NOT internal""",
        [catalog],
    ).fetchall()
    for schema, table, view in listed:
        name = ".".join('"' + part.replace('"', '""') + '"' for part in (catalog, schema, table))
        columns = [(c[0], in_iceberg(c[1])) for c in con.execute(f"DESCRIBE {name}").fetchall()]
        rows = 0 if view else con.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
        found[f"{schema}.{table}"] = {"columns": columns, "rows": rows, "view": view}
    return found


def inlined(con, catalog):
    """The tables with rows or deletes that DuckLake keeps in the catalog, not in files."""
    meta = f"__ducklake_metadata_{catalog}"

    def holds_rows(name):
        try:
            columns = [c[0] for c in con.execute(f'DESCRIBE {meta}."{name}"').fetchall()]
        except duckdb.CatalogException:
            return False
        # Named `end_snapshot` before DuckLake 1.1. The columns of the table itself come after it.
        end = next((c for c in columns if c in ("end_snapshot", "_ducklake_end_snapshot")), None)
        live = f'WHERE "{end}" IS NULL' if end and "_data_" in name else ""
        return con.execute(f'SELECT count(*) FROM {meta}."{name}" {live}').fetchone()[0] > 0

    names = con.execute(
        f"""SELECT s.schema_name || '.' || t.table_name, 'ducklake_inlined_delete_' || t.table_id,
            (SELECT list(i.table_name) FROM {meta}.ducklake_inlined_data_tables i WHERE i.table_id = t.table_id)
        FROM {meta}.ducklake_table t JOIN {meta}.ducklake_schema s USING (schema_id)
        WHERE t.end_snapshot IS NULL AND s.end_snapshot IS NULL"""
    ).fetchall()
    return {table for table, deletes, data in names if any(map(holds_rows, [deletes, *(data or [])]))}


def hidden(con, catalog):
    """The tables and views that the descriptions hide."""
    described = con.execute(
        """SELECT count(*) FROM duckdb_columns() WHERE database_name = ? AND schema_name = '_tabledoc'
        AND table_name = 'tables' AND column_name = 'hidden'""",
        [catalog],
    ).fetchone()[0]
    if not described:
        return set()
    rows = con.execute(f"SELECT schema_name || '.' || table_name FROM {catalog}._tabledoc.tables WHERE hidden")
    return {name for (name,) in rows.fetchall()}


def distributed(con, catalog):
    """The tables of v1 without its hidden views, which v2 leaves out."""
    unseen = hidden(con, catalog)
    return {name: t for name, t in tables(con, catalog).items() if not (t["view"] and name in unseen)}


def v1(root):
    version = get(f"{root}/refs/heads/main").decode().strip()
    with connect() as con:
        con.execute(f"ATTACH 'ducklake:{root}/versions/{version}/metadata.db' AS l (READ_ONLY)")
        found = distributed(con, "l")
        files = con.execute(
            """SELECT s.schema_name || '.' || t.table_name, f.path, f.file_size_bytes
            FROM __ducklake_metadata_l.ducklake_data_file f
            JOIN __ducklake_metadata_l.ducklake_table t USING (table_id)
            JOIN __ducklake_metadata_l.ducklake_schema s USING (schema_id)
            WHERE f.end_snapshot IS NULL AND t.end_snapshot IS NULL AND s.end_snapshot IS NULL"""
        ).fetchall()
        for table in inlined(con, "l") & found.keys():
            files.append((table, "rows in the catalog", 0))
    for table, value in found.items():
        value["files"] = sorted((p.rsplit("/", 1)[-1], n) for t, p, n in files if t == table)
    return version, found


def latest_manifest(root, read):
    listing = json.loads(read(f"{root}/datapackage.json"))
    validate_history(listing)
    active = [r for r in listing["resources"] if not inactive(r)]
    if not active:
        raise ValueError("No active version")

    latest = max(active, key=number)
    commit = str(UUID(latest["fdl:commit"]))
    if latest["path"] not in (paths(commit) if "fdl:version" in latest else paths(commit)[:1]):
        raise ValueError("Unexpected commit path")
    raw = read(f"{root}/{latest['path']}")
    if latest.get("hash") != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise ValueError("Manifest hash mismatch")
    manifest = json.loads(raw)
    if (manifest["fdl:commit"] != commit or manifest["name"] != listing["name"]
            or "fdl:withdrawn" in manifest or "fdl:expired" in manifest):
        raise ValueError("Unexpected manifest")
    if listing.get("id") and listing["id"] != dataset_id(manifest):
        raise ValueError("Dataset ID mismatch")
    return latest, manifest


def v2(root):
    latest, manifest = latest_manifest(root, get)
    commit = latest["fdl:commit"]
    # Only legacy publications update the unversioned REST alias. New releases
    # expose the catalog at the exact commit selected from the verified index.
    if "fdl:version" in latest:
        served = json.loads(get(f"{root}/rest/v1/config"))["overrides"]["prefix"]
        if served != commit:
            raise ValueError(f"/rest serves {served}, not the latest version {commit}")
    with connect() as con:
        con.execute(f"ATTACH '' AS i (TYPE iceberg, ENDPOINT '{root}/rest/{commit}', AUTHORIZATION_TYPE 'none', READ_ONLY)")
        found = tables(con, "i")
    resources = {qualified(r["name"]): r for r in manifest["resources"] if is_table(r)}
    if resources.keys() != found.keys():
        raise ValueError(f"Catalog and manifest tables differ: {sorted(resources.keys() ^ found.keys())}")
    for name, table in found.items():
        files = data_files(resources[name], commit, root + "/", lambda path: get(f"{root}/{path}"))
        table["files"] = sorted((f["path"].rsplit("/", 1)[-1], f["bytes"]) for f in files)
    return f"{version_number(latest)} {latest['fdl:commit']}", found


def differences(old, new):
    for table in sorted(old.keys() | new.keys()):
        if table not in old or table not in new:
            yield f"{table}: only in {'v1' if table in old else 'v2'}"
            continue
        a, b = old[table], new[table]
        if a["rows"] != b["rows"]:
            yield f"{table}: {a['rows']} rows in v1, {b['rows']} in v2"
        for part in ("columns", "files"):
            changed = sorted(set(a[part]) ^ set(b.get(part, [])))
            if changed:
                more = ", ..." if len(changed) > SHOWN else ""
                yield f"{table}: {len(changed)} {part} differ: {', '.join(map(str, changed[:SHOWN]))}{more}"


def main(names):
    if not names:
        print(__doc__, file=sys.stderr)
        return 2
    status = 0
    for name in names:
        try:
            (old, before), (new, after) = v1(f"{ROOT}/{name}"), v2(f"{ROOT}/{name}")
        except (OSError, KeyError, EOFError, ValueError, TypeError, AttributeError, duckdb.Error) as error:
            print(f"{name}: could not be read: {error}")
            status = 2
            continue
        found = list(differences(before, after))
        rows = sum(t["rows"] for t in before.values())
        print(f"{name}: v1 {old}, v2 {new}: {len(before)} tables, {rows} rows: {len(found)} differences")
        for line in found:
            print(f"  {line}")
        status = max(status, bool(found))
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
