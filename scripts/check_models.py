"""Check that a dataset's dbt models follow the layers and the idempotency rules.

README.md「層の切り方」「冪等に作る」. Run from the dataset's repository; build-fdl.sh
runs it before the build, so a model that breaks a rule makes no version.

- every model sits in a raw, stg, intermediate or mart folder (models/<schema>/<layer>/...)
- only raw reads files (read_parquet, read_csv, st_read, ...), except the tables kept
  by hand under reference/
- stg refs raw only, intermediate refs stg or intermediate only, mart refs stg, intermediate
  or mart only, raw refs no other layer. Refs in Python models (dbt.ref("x")) are checked too
- an incremental model has a unique_key, an is_incremental() block or the
  replace_partitions strategy (macros/replace_partitions.sql), so building the same
  input again adds no row twice; incremental is set in the model's own
  config(), not in dbt_project.yml or a .yml file, so this check can see it
- dbt's yml holds no description: no `description` and no `meta` (README.md「メタデータ」).
  The description of a table goes in its own tabledoc table file, so each table's
  description is a file of its own

Only refs with a literal name are checked, and reads and refs inside macros are
not followed.

Usage: python check_models.py [models dir]   (default: models)
Exit status 1 with one line per problem.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

LAYERS = ("raw", "stg", "intermediate", "mart")
# A read whose first argument is a path under reference/ (tables kept by hand) is allowed anywhere.
# FROM 'data/x.parquet' (DuckDB's replacement scan) reads a file too.
READS = re.compile(
    r"\b(?:read_(?:parquet|csv|csv_auto|json|json_auto|json_objects|ndjson|ndjson_objects|text|blob|xlsx)"
    r"|parquet_scan|st_read)\s*\(\s*(?!\[?\s*'(?:\./)?reference/)"
    r"|\b(?:from|join)\s+'(?!(?:\./)?reference/)[^']*\.(?:parquet|csv|tsv|json|jsonl|ndjson|xlsx|gpkg|geojson|shp)"
    r"(?:\.gz|\.zst)?'",
    re.I,
)
# Any ref with a literal name, also inside {%- ... %} or {{- ... -}}. A name built at
# render time (ref('raw_' ~ y)) cannot be read here.
REF = re.compile(r"\bref\(\s*['\"]([^'\"]+)['\"]\s*\)")
INCREMENTAL = re.compile(r"materialized\s*=\s*['\"]incremental['\"]")
# What keeps an incremental model from adding a row twice: a key, a filter on what is
# there already, or replacing whole partitions (macros/replace_partitions.sql).
KEPT_IDEMPOTENT = re.compile(r"unique_key|is_incremental\(\)|incremental_strategy\s*=\s*['\"]replace_partitions['\"]")
# Set in dbt_project.yml or a properties file, where the SQL check cannot see the key.
INCREMENTAL_YML = re.compile(r"^\s*\+?materialized\s*:\s*['\"]?incremental\b", re.M)
# String literals are kept, so a glob such as 'data/*/x' or '--' in a string is not
# taken for the start of a comment.
COMMENT = re.compile(r"('(?:[^']|'')*')|\{#.*?#\}|--[^\n]*|/\*.*?\*/", re.S)
# A dbt properties file (one with models:, sources:, seeds: ... at the top), not a tabledoc file.
# A file of semantic_models: and metrics: only is left alone: a metric's description has no other place.
DBT_PROPERTIES = re.compile(r"^(?:models|sources|seeds|snapshots|exposures)\s*:", re.M)
DESCRIPTION_KEY = re.compile(r"^\s*(?:-\s*)?(description|meta)\s*:", re.M)
COMMENT_YML = re.compile(r"^\s*#[^\n]*", re.M)
MAY_REF = {
    "raw": {"raw"},
    "stg": {"raw"},
    "intermediate": {"stg", "intermediate"},
    "mart": {"stg", "intermediate", "mart"},
}


def layer(path: Path) -> str | None:
    return next((part for part in path.parts[:-1] if part in LAYERS), None)


def problems(models: Path) -> list[str]:
    files = sorted([*models.rglob("*.sql"), *models.rglob("*.py")])
    layers = {f.stem: layer(f.relative_to(models)) for f in files}
    found = []
    for f in files:
        rel = f.relative_to(models)
        own = layers[f.stem]
        python = f.suffix == ".py"
        sql = f.read_text() if python else COMMENT.sub(lambda m: m.group(1) or "", f.read_text())
        if own is None:
            found.append(f"{rel}: not in a raw, stg, intermediate or mart folder")
            continue
        if not python and own != "raw" and READS.search(sql):
            found.append(f"{rel}: reads files outside raw")
        for name in REF.findall(sql):
            # A ref to anything but a model (a seed from reference/) is allowed.
            other = layers.get(name)
            if other and other not in MAY_REF[own]:
                found.append(f"{rel}: {own} refs {other} model {name}")
        if INCREMENTAL.search(sql) and not KEPT_IDEMPOTENT.search(sql):
            found.append(f"{rel}: incremental with no unique_key or is_incremental() filter")
    for f in [models.parent / "dbt_project.yml", *sorted(models.rglob("*.yml"))]:
        if f.is_file() and INCREMENTAL_YML.search(f.read_text()):
            name = f.name if f.parent == models.parent else f.relative_to(models)
            found.append(f"{name}: incremental set outside the model; set it in the model's config()")
    for f in sorted([*models.rglob("*.yml"), *models.rglob("*.yaml")]):
        text = f.read_text()
        if DBT_PROPERTIES.search(text) and not f.name.endswith((".tabledoc.yml", ".table.yml")) and not re.search(r"^\$schema\s*:", text, re.M):
            keys = sorted({m.group(1) for m in DESCRIPTION_KEY.finditer(COMMENT_YML.sub("", text))})
            if keys:
                found.append(
                    f"{f.relative_to(models)}: {' and '.join(keys)} in dbt's yml; "
                    "write the description in the table's own tabledoc file"
                )
    return found


def main(argv: list[str]) -> int:
    models = Path(argv[1] if len(argv) > 1 else "models")
    if not models.is_dir():
        return 0
    found = problems(models)
    for line in found:
        print(line, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
