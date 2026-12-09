"""Check the published names of a dataset's tables and columns.

README.md「名前」. build-fdl.sh runs it after the build on dbt's target/manifest.json
and prints what it finds; with --strict a finding stops the build.

- a schema is not main
- no raw or stg table is published (README.md「層の切り方」)
- a table is snake_case and does not start with mart_, its schema or the dataset.
  Intermediate tables and tables marked `hidden: true` are not checked
- a column is snake_case and is not an alias of a name in queria-io/vocabulary's
  data_elements.csv (lg_code is local_government_code) or of a name README.md fixes
  (fetched_at is retrieved_at, mesh1 is mesh_80km_code). A suffix counts too
  (office_lat is office_latitude)

Tables that copy a standard format keep its names: list them in dbt_project.yml as
`vars: {standard_tables: ["main.stops", "ods.*"]}` (schema.table, * matches any).
The columns are read from each table's <model>.tabledoc.yml.

Usage: python check_names.py <target/manifest.json> <dataset> [--strict] [--vocabulary <csv path or URL>]
"""

from __future__ import annotations

import csv
import fnmatch
import io
import json
import re
import sys
import urllib.request
from pathlib import Path

import yaml

VOCABULARY = "https://raw.githubusercontent.com/queria-io/vocabulary/main/data_elements.csv"
SNAKE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
LAYERS = ("raw_", "stg_", "mart_")
# Generic words vocabulary lists as aliases of address parts (Google's and Mapbox's
# names): a column so named is often something else (economy_watchers' region).
GENERIC = {"area", "region", "place", "locality", "block", "address", "neighborhood"}
# Names README.md「名前」 fixes that vocabulary does not hold.
FIXED = {
    "fetched_at": "retrieved_at",
    "mesh1": "mesh_80km_code",
    "mesh1_code": "mesh_80km_code",
    "mesh2": "mesh_10km_code",
    "mesh2_code": "mesh_10km_code",
    "mesh3": "mesh_1km_code",
    "mesh3_code": "mesh_1km_code",
}


def renames(rows: list[dict[str, str]]) -> dict[str, str]:
    """alias -> name from vocabulary's data_elements.csv, plus the names fixed here."""
    found = {
        alias.strip(): row["name"]
        for row in rows
        for alias in (row.get("aliases") or "").split(";")
        if alias.strip() and alias.strip() not in GENERIC
    }
    return {**found, **FIXED}


def load_vocabulary(where: str) -> list[dict[str, str]]:
    if re.match(r"https?://", where):
        with urllib.request.urlopen(where, timeout=30) as response:
            text = response.read().decode()
    else:
        text = Path(where).read_text()
    return list(csv.DictReader(io.StringIO(text)))


def column_problem(name: str, names: dict[str, str]) -> str | None:
    if not SNAKE.match(name):
        return "not snake_case"
    if name in names:
        return f"use {names[name]}"
    suffix = next((a for a in sorted(names, key=len, reverse=True) if name.endswith("_" + a)), None)
    if suffix:
        return f"use {name[: -len(suffix)]}{names[suffix]}"
    return None


def table_problem(schema: str, table: str, dataset: str) -> str | None:
    if not SNAKE.match(table):
        return "not snake_case"
    layer = next((p for p in LAYERS[:2] if table.startswith(p)), None)
    if layer:
        return f"a {layer[:-1]} table is published; make the model ephemeral"
    prefix = next((p for p in (*LAYERS[2:], schema + "_", dataset + "_") if table.startswith(p)), None)
    if prefix:
        return f"starts with {prefix}; set vars: {{public_names: true}} or rename the model"
    return None


def problems(manifest: dict, dataset: str, root: Path, names: dict[str, str], standard: list[str]) -> list[str]:
    found = []
    for node in sorted(manifest.get("nodes", {}).values(), key=lambda n: n.get("original_file_path", "")):
        if (
            node.get("resource_type") != "model"
            or node.get("database") != dataset
            or node.get("config", {}).get("materialized") == "ephemeral"
            or "intermediate" in Path(node.get("original_file_path", "")).parts
        ):
            continue
        described = root / re.sub(r"\.(sql|py)$", ".tabledoc.yml", node["original_file_path"])
        doc = (yaml.safe_load(described.read_text()) or {}) if described.is_file() else {}
        if doc.get("hidden"):
            continue
        schema, table = node["schema"], node.get("alias") or node["name"]
        where = f"{schema}.{table}"
        if schema == "main":
            found.append(f"{where}: schema main; name the schema after the topic")
        if problem := table_problem(schema, table, dataset):
            found.append(f"{where}: {problem}")
        if any(fnmatch.fnmatchcase(where, p) for p in standard):
            continue
        for column in doc.get("columns") or []:
            name = str(column.get("name", ""))
            if problem := column_problem(name, names):
                found.append(f"{where}.{name}: {problem}")
    return found


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if a != "--strict"]
    vocabulary = VOCABULARY
    if "--vocabulary" in args:
        i = args.index("--vocabulary")
        vocabulary = args[i + 1]
        del args[i : i + 2]
    if len(args) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    manifest_path, dataset = Path(args[0]), args[1]
    root = manifest_path.resolve().parent.parent
    project = yaml.safe_load((root / "dbt_project.yml").read_text()) or {}
    standard = list((project.get("vars") or {}).get("standard_tables") or [])
    try:
        names = renames(load_vocabulary(vocabulary))
    except OSError as e:
        print(f"check_names: could not read the vocabulary ({e}); checking without it", file=sys.stderr)
        names = dict(FIXED)
    found = problems(json.loads(manifest_path.read_text()), dataset, root, names, standard)
    for line in found:
        print(f"name: {line}", file=sys.stderr)
    return 1 if found and "--strict" in argv else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
