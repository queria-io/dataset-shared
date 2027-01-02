"""The numbers a dataset declares in its table description files: check them, print
their SQL, or run it.

A number is a metric of a table (from an Ossie resource or the table file) plus how to show it, written under `annotations.queria.metrics` with
the metric's name as the key:

    metrics:
      - name: unemployment_rate
        expr: "avg(value) filter (where indicator_code = '08' and frequency = '月次')"
    annotations:
      queria:
        metrics:
          unemployment_rate:
            title: {ja: 完全失業率, en: Unemployment rate}
            aliases: [失業率]
            unit: {ja: "%", en: "%"}
            time: {column: time, label: time_name}
            by: [{column: area_code, label: area_name}]
            default: {area_code: "00000"}
            chart: [trend]
            caveats: {ja: ..., en: ...}

- the metric's `expr` holds every condition of the number, so a reader of `metrics` alone
  gets the same value: `avg(value) filter (where indicator_code = '08')`, without `agg`
- `where` (optional) repeats that condition to read fewer rows. It must also be in `expr`
- `time` is the column that orders the periods, and `label` the column shown for it
- `by` lists the columns the number can be split by (a name, or `{column, label}`)
- `rollup` lists columns that form a hierarchy, widest first (prefecture, then city). The
  number is computed at every height: with no column, with the first, with the first two, ...
  so a ratio is computed again at each height and not added up from the rows below
- `scale` (optional) multiplies the metric into the unit that is shown: a column in
  thousands of persons with `scale: 1000` is shown in persons, and `unit` names the shown unit
- `unit` may name columns when the unit differs by row: `unit: {columns: {ja: unit_ja, en: unit_en}}`.
  Their values go with each value
- a `by` column whose values are names of vocabulary indicators says so with `vocabulary: indicators`
  (`{column: indicator, label: title_ja, vocabulary: indicators}`): a reader takes the titles and
  other names of each value from vocabulary, so they are not written again here
- `default` fixes the `by` columns to the one value shown when no value is asked for.
  A number without it has no single value: it is shown as a ranking
- `chart` lists the charts the number can be drawn as; the first one is the default

Usage:
  python metric_values.py check [repo]     exit 1 with one line per problem
  python metric_values.py sql [repo]       print each number's SQL
  python metric_values.py run [repo]       run each SQL with `uvx queria sql` and print the latest values as JSON lines
  python metric_values.py write <out> <repo>...
                                           write the numbers and their values as Parquet files in <out> (needs duckdb):
                                           metrics.parquet (one row per number), names.parquet (one row per title and
                                           alias) and values.parquet (one row per number and value of its columns, with
                                           the latest value, the one before it and the last periods as JSON).
                                           A row whose latest value is NULL is not written

`write` keeps, for a number with `default`, the default row and the rows where one of the
default's columns is left open (every area at the default item, every item at the default
area), so a table with many columns does not grow into every combination.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import yaml

if __package__:
    from . import fdl_files
else:
    import fdl_files

CHARTS = ("trend", "rank", "map", "breakdown", "none")
LAYERS = ("mart_",)
# How many of the last periods `write` keeps for a chart.
PERIODS = 120
# tabledoc's `agg` values as SQL. percentile needs a level the metric does not carry, so it is not read.
AGGREGATES = {
    "sum": "sum({})",
    "max": "max({})",
    "min": "min({})",
    "count": "count({})",
    "count_distinct": "count(DISTINCT {})",
    "sum_boolean": "count_if({})",
    "average": "avg({})",
    "median": "median({})",
}


def table_name(path: Path, dataset: str) -> str:
    """`<dataset>.<schema>.<table>` of a table file under models/<schema>/<layer>/."""
    schema = path.parts[path.parts.index("models") + 1]
    stem = path.name.removesuffix(".tabledoc.yml").removesuffix(".fdl.yml").removesuffix(".fdl.md")
    for prefix in (*LAYERS, f"{schema}_", f"{dataset}_"):
        stem = stem.removeprefix(prefix)
    return f"{dataset}.{schema}.{stem}"


def by_columns(shown: dict, key: str = "by") -> list[dict]:
    return [
        {"column": by, "label": by} if isinstance(by, str) else {"label": by["column"], **by}
        for by in shown.get(key) or []
    ]


def unit_columns(shown: dict) -> list[str]:
    """The columns that hold the unit, when it differs by row (`unit: {columns: {ja: unit_ja, en: unit_en}}`)."""
    return list(dict.fromkeys(((shown.get("unit") or {}).get("columns") or {}).values()))


def parts(by: dict) -> list[str]:
    return list(dict.fromkeys([by["column"], by["label"]]))


def ossie_metrics(repo: Path) -> dict:
    """Index local model metrics by physical table. Resolve only the ones used for display."""
    if not (repo / "datapackage.json").is_file():
        return {}
    index = {}
    for resource in fdl_files.package(repo).get("resources", []):
        path = resource.get("path")
        if not isinstance(path, str):
            continue
        media = (resource.get("mediatype") or "").split(";")[0].strip().lower()
        if media != "application/vnd.ossie+json" and not path.lower().endswith((".ossie.yaml", ".ossie.yml", ".ossie.json")):
            continue
        file = (repo / path).resolve()
        if Path(path).is_absolute() or ".." in Path(path).parts or not file.is_relative_to(repo.resolve()):
            raise ValueError(f"Expected a local Ossie resource: {path}")
        is_json = media == "application/vnd.ossie+json" or file.suffix.lower() == ".json"
        model = json.loads(file.read_text()) if is_json else fdl_files.parse(file)
        for dataset in model["datasets"]:
            source = dataset["source"]
            parts = source.get("identifier", [])
            if source.get("kind") != "table" or not isinstance(parts, list) or len(parts) != 2:
                continue
            for metric in dataset.get("metrics", []):
                key = (".".join(parts), metric["name"])
                index.setdefault(key, []).append((dataset, metric))
    return index


def display_metric(index: dict, table: str, name: str, record: dict) -> dict | None:
    """Only translate plain column aggregates. Never splice model SQL into a query."""
    matches = index.get((table, name), [])
    local = [m for m in record.get("metrics") or [] if m["name"] == name]
    if len(matches) + len(local) > 1:
        raise ValueError(f"Ambiguous metric: {table}.{name}")
    if not matches:
        return local[0] if local else None
    dataset, metric = matches[0]
    sql = metric["expression"]["sql"].strip()
    match = re.fullmatch(r"(sum|max|min|count|avg|median)\s*\(\s*([a-z_]\w*)\s*\)", sql, re.I | re.ASCII)
    if not match or dataset.get("filters") or metric.get("filters"):
        raise ValueError(f"Unsupported Ossie expression: {table}.{name}")
    agg, field = match.groups()
    fields = [f for f in dataset["fields"] if f["name"] == field]
    if len(fields) != 1:
        raise ValueError(f"Expected one Ossie field: {table}.{field}")
    column = fields[0]["expression"]["sql"].strip()
    if re.fullmatch(r'"[A-Za-z_]\w*"', column, re.ASCII):
        column = column[1:-1]
    if not re.fullmatch(r"[A-Za-z_]\w*", column, re.ASCII) or column not in {c["name"] for c in record["columns"]}:
        raise ValueError(f"Expected a declared column: {table}.{field}")
    return {"name": name, "agg": "average" if agg.lower() == "avg" else agg.lower(), "expr": column}


def numbers(repo: Path) -> list[dict]:
    """Display annotations choose which metrics get a chart."""
    dataset = yaml.safe_load((repo / "dbt_project.yml").read_text())["name"]
    index = ossie_metrics(repo)
    result = []
    patterns = ("*.tabledoc.yml", "*.fdl.yml", "*.fdl.md")
    for path in sorted(p for pattern in patterns for p in (repo / "models").rglob(pattern)):
        record = (yaml.safe_load(path.read_text()) or {}) if path.name.endswith(".tabledoc.yml") else fdl_files.parse(path)
        shown = (record.get("annotations") or {}).get("queria", {}).get("metrics") or {}
        if not shown:
            continue
        table = None if path.name.endswith(".tabledoc.yml") else record.get("table")
        table = table or table_name(path.relative_to(repo), dataset).split(".", 1)[1]
        if not re.fullmatch(r"[A-Za-z_]\w*\.[A-Za-z_]\w*", table, re.ASCII):
            raise ValueError(f"Invalid table: {table}")
        for name, options in shown.items():
            result.append({
                "table": f"{dataset}.{table}",
                "file": str(path.relative_to(repo)),
                "name": name,
                "metric": display_metric(index, table, name, record),
                "columns": [column["name"] for column in record.get("columns") or []],
                "shown": options or {},
            })
    return result


def problems(number: dict) -> list[str]:
    shown, columns = number["shown"], number["columns"]
    time = shown.get("time") or {}
    named = [by["column"] for key in ("by", "rollup") for by in by_columns(shown, key)]
    return [
        *(["no metric of this name in metrics:"] if not number["metric"] else []),
        *(
            ["where is not in the metric's expr: write the condition there too (filter (where ...))"]
            if number["metric"] and shown.get("where") and squeezed(shown["where"]) not in squeezed(number["metric"]["expr"])
            else []
        ),
        *(f"agg is not read: {agg}" for agg in [(number["metric"] or {}).get("agg")] if agg and agg not in AGGREGATES),
        *(["title needs ja and en"] if not {"ja", "en"} <= set(shown.get("title") or {}) else []),
        *(
            ["unit needs ja and en, or columns with ja and en"]
            if not {"ja", "en"} <= set((shown.get("unit") or {}).get("columns") or shown.get("unit") or {})
            else []
        ),
        *(f"unit.columns is not a column: {column}" for column in unit_columns(shown) if column not in columns),
        *(["time needs a column or a label"] if not (time.get("column") or time.get("label")) else []),
        *([f"time.column is not a column: {time['column']}"] if time.get("column") and time["column"] not in columns else []),
        *(f"by or rollup is not a column: {column}" for column in named if column not in columns),
        *(f"default is not in by or rollup: {column}" for column in shown.get("default") or {} if column not in named),
        *(["scale is not a number"] if not isinstance(shown.get("scale", 1), (int, float)) else []),
        *(["chart is empty"] if not shown.get("chart") else []),
        *(f"chart is not one of {', '.join(CHARTS)}: {chart}" for chart in shown.get("chart") or [] if chart not in CHARTS),
    ]


def squeezed(text: str) -> str:
    return "".join(str(text).lower().split())


def value(metric: dict) -> str:
    """The metric as SQL. A metric without `agg` holds the whole expression (a ratio of two sums)."""
    return AGGREGATES[metric["agg"]].format(metric["expr"]) if metric.get("agg") else metric["expr"]


def quoted(text: object) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def shown_value(number: dict) -> str:
    """The metric in the unit that is shown: `scale` turns thousands of persons into persons."""
    scale = number["shown"].get("scale")
    return f"({value(number['metric'])}) * {scale}" if scale else value(number["metric"])


def sql(number: dict, fixed: dict | None = None) -> str:
    """One row per period, per value of the `by` columns that `fixed` (`default`) leaves open, and per height of `rollup`."""
    shown, time = number["shown"], number["shown"].get("time") or {}
    fixed = (shown.get("default") or {}) if fixed is None else fixed
    open_by = [by for by in by_columns(shown) if by["column"] not in fixed]
    heights = [by for by in by_columns(shown, "rollup") if by["column"] not in fixed]
    periods = [
        *([f"{time['column']} AS period"] if time.get("column") else []),
        *([f"{time['label']} AS period_label"] if isinstance(time.get("label"), str) else []),
    ]
    keys = [*(part for by in [*heights, *open_by] for part in parts(by)), *unit_columns(shown), *periods]
    conditions = [
        *([f"({shown['where']})"] if shown.get("where") else []),
        *(f"{column} = {quoted(wanted)}" for column, wanted in fixed.items()),
    ]
    groups = [
        *(part for by in open_by for part in parts(by)),
        *unit_columns(shown),
        *(part.split(" AS ")[0] for part in periods),
        *([f"ROLLUP({', '.join('(' + ', '.join(parts(by)) + ')' for by in heights)})"] if heights else []),
    ]
    return "\n".join(
        [
            f"SELECT {', '.join([*keys, shown_value(number) + ' AS value'])}",
            f"FROM {number['table']}",
            *([f"WHERE {' AND '.join(conditions)}"] if conditions else []),
            *([f"GROUP BY {', '.join(groups)}"] if groups else []),
            # A period the number's condition leaves empty (a yearly row of a monthly number) is not a period of it.
            f"HAVING {value(number['metric'])} IS NOT NULL",
            *(["ORDER BY period"] if time.get("column") else []),
        ]
    )


def latest(number: dict) -> str:
    """The newest period's row of each value of the open columns, with the row before it."""
    shown = number["shown"]
    fixed = shown.get("default") or {}
    open_by = [
        by["column"] for key in ("rollup", "by") for by in by_columns(shown, key) if by["column"] not in fixed
    ]
    if not (shown.get("time") or {}).get("column"):
        return sql(number)
    over = f"({'PARTITION BY ' + ', '.join(open_by) + ' ' if open_by else ''}ORDER BY period)"
    return (
        f"SELECT *, lag(value) OVER {over} AS previous_value\nFROM (\n{sql(number)}\n)\n"
        f"QUALIFY row_number() OVER {over.replace('ORDER BY period', 'ORDER BY period DESC')} = 1"
    )


def key(number: dict) -> str:
    return f"{number['table']}.{number['name']}"


def series(number: dict, fixed: dict) -> str:
    """One row per value of the columns: its key, the columns' values as JSON and the last periods, oldest first."""
    shown = number["shown"]
    columns = [by for name in ("rollup", "by") for by in by_columns(shown, name)]
    is_open = [by for by in columns if by["column"] not in fixed]
    in_key = [
        quoted(fixed[by["column"]]) if by["column"] in fixed else f"coalesce(CAST({by['column']} AS VARCHAR), '')"
        for by in columns
    ]
    axes = [f"{quoted(part)}, {part}" for part in [*(part for by in is_open for part in parts(by)), *unit_columns(shown)]]
    has_time = bool((shown.get("time") or {}).get("column"))
    has_label = isinstance((shown.get("time") or {}).get("label"), str)
    point = (
        f"{{'period': {'CAST(period AS VARCHAR)' if has_time else 'NULL::VARCHAR'}, "
        f"'label': {'CAST(period_label AS VARCHAR)' if has_label else 'NULL::VARCHAR'}, 'value': CAST(value AS DOUBLE)}}"
    )
    return "\n".join(
        [
            f"SELECT {quoted(key(number))} AS metric_key,",
            f"  concat_ws('|', {', '.join([quoted(key(number)), *in_key])}) AS value_key,",
            f"  CAST(json_object({', '.join(axes)}) AS VARCHAR) AS axes,",
            f"  list({point}{' ORDER BY period' if has_time else ''})[-{PERIODS}:] AS series",
            f"FROM (\n{sql(number, fixed)}\n)",
            "GROUP BY ALL",
        ]
    )


def all_series(number: dict) -> list[str]:
    """The default row, and the rows with one of the default's columns left open."""
    fixed = number["shown"].get("default") or {}
    return [series(number, fixed), *(series(number, {k: v for k, v in fixed.items() if k != left}) for left in fixed)]


def write(out: Path, declared: list[dict]) -> None:
    import duckdb

    out.mkdir(parents=True, exist_ok=True)
    statements = [statement for number in declared for statement in all_series(number)]
    files = [str(out / f"part-{index}.parquet") for index, _ in enumerate(statements)]
    for statement, file in zip(statements, files, strict=True):
        subprocess.run(["uvx", "queria", "sql", statement, "--out", file], check=True, stdout=subprocess.DEVNULL)
    described = [
        {
            "metric_key": key(n),
            "table_name": n["table"],
            "name": n["name"],
            "title_ja": n["shown"]["title"]["ja"],
            "title_en": n["shown"]["title"]["en"],
            "definition": json.dumps({**n["shown"], "expr": value(n["metric"])}, ensure_ascii=False),
            "sql": sql(n),
            "computed_on": datetime.now(UTC).date().isoformat(),
        }
        for n in declared
    ]
    names = [
        {**{k: d[k] for k in ("metric_key", "title_ja", "title_en")}, "term": term}
        for n, d in zip(declared, described, strict=True)
        for term in dict.fromkeys([d["title_ja"], d["title_en"], *(n["shown"].get("aliases") or [])])
    ]
    (out / "metrics.json").write_text(json.dumps(described, ensure_ascii=False))
    (out / "names.json").write_text(json.dumps(names, ensure_ascii=False))
    db = duckdb.connect()
    for table in ("metrics", "names"):
        db.execute(f"COPY (SELECT * FROM read_json('{out / table}.json')) TO '{out / table}.parquet'")
        (out / f"{table}.json").unlink()
    db.execute(
        f"""COPY (
            SELECT metric_key, value_key, axes, series[-1].value AS value, series[-2].value AS previous_value,
              coalesce(series[-1].label, series[-1].period) AS period, CAST(to_json(series) AS VARCHAR) AS series
            FROM read_parquet({files})
            WHERE series[-1].value IS NOT NULL
            QUALIFY row_number() OVER (PARTITION BY value_key ORDER BY len(axes) DESC) = 1
            ORDER BY value_key
        ) TO '{out / "values.parquet"}'"""
    )
    for file in files:
        Path(file).unlink()


def run(statement: str) -> list[dict]:
    done = subprocess.run(
        ["uvx", "queria", "sql", statement, "--format", "json"], capture_output=True, text=True, check=True
    )
    return json.loads(done.stdout)


def main(argv: list[str]) -> int:
    command, repo = argv[1], Path(argv[2] if len(argv) > 2 else ".")
    if command == "write":
        declared = [number for path in argv[3:] for number in numbers(Path(path))]
        found = [f"{n['file']}: {n['name']}: {problem}" for n in declared for problem in problems(n)]
        if found:
            print("\n".join(found))
            return 1
        write(repo, declared)
        print(f"{len(declared)} numbers written to {repo}")
        return 0
    declared = numbers(repo)
    if command == "check":
        found = [f"{n['file']}: {n['name']}: {problem}" for n in declared for problem in problems(n)]
        print("\n".join(found) or f"{len(declared)} numbers, no problem")
        return 1 if found else 0
    for number in declared:
        if command == "sql":
            print(f"-- {number['table']} {number['name']}\n{latest(number)}\n")
        if command == "run":
            rows = run(latest(number))
            print(json.dumps({"table": number["table"], "name": number["name"], "rows": len(rows), "first": rows[:3]}, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
