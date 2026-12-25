"""The numbers a dataset declares in its table description files: check them, print
their SQL, or run it.

A number is a metric of a table (`metrics:` in the table's tabledoc file, which holds
the expression) plus how to show it, written under `annotations.queria.metrics` with
the metric's name as the key:

    metrics:
      - {name: unemployment_rate, agg: average, expr: value}
    annotations:
      queria:
        metrics:
          unemployment_rate:
            title: {ja: 完全失業率, en: Unemployment rate}
            aliases: [失業率]
            unit: {ja: "%", en: "%"}
            where: "indicator_code = '08' and frequency = '月次'"
            time: {column: time, label: time_name}
            by: [{column: area_code, label: area_name}]
            default: {area_code: "00000"}
            chart: [trend]
            caveats: {ja: ..., en: ...}

- `where` keeps the rows the number counts (a SQL condition)
- `time` is the column that orders the periods, and `label` the column shown for it
- `by` lists the columns the number can be split by (a name, or `{column, label}`)
- `rollup` lists columns that form a hierarchy, widest first (prefecture, then city). The
  number is computed at every height: with no column, with the first, with the first two, ...
  so a ratio is computed again at each height and not added up from the rows below
- `default` fixes the `by` columns to the one value shown when no value is asked for.
  A number without it has no single value: it is shown as a ranking
- `chart` lists the charts the number can be drawn as; the first one is the default

Usage:
  python metric_values.py check [repo]     exit 1 with one line per problem
  python metric_values.py sql [repo]       print each number's SQL
  python metric_values.py run [repo]       run each SQL with `uvx queria sql` and print the latest values as JSON lines
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import yaml

CHARTS = ("trend", "rank", "map", "breakdown", "none")
LAYERS = ("mart_",)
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
    stem = path.name.removesuffix(".tabledoc.yml").removesuffix(".fdl.yml")
    for prefix in (*LAYERS, f"{schema}_", f"{dataset}_"):
        stem = stem.removeprefix(prefix)
    return f"{dataset}.{schema}.{stem}"


def by_columns(shown: dict, key: str = "by") -> list[dict]:
    return [
        {"column": by, "label": by} if isinstance(by, str) else {"label": by["column"], **by}
        for by in shown.get(key) or []
    ]


def parts(by: dict) -> list[str]:
    return list(dict.fromkeys([by["column"], by["label"]]))


def numbers(repo: Path) -> list[dict]:
    """Every number the repository's table files declare."""
    dataset = yaml.safe_load((repo / "dbt_project.yml").read_text())["name"]
    files = sorted([*repo.glob("models/**/*.tabledoc.yml"), *repo.glob("models/**/*.fdl.yml")])
    records = [(path, yaml.safe_load(path.read_text()) or {}) for path in files]
    return [
        {
            "table": table_name(path.relative_to(repo), dataset),
            "file": str(path.relative_to(repo)),
            "name": name,
            "metric": next((m for m in record.get("metrics") or [] if m.get("name") == name), None),
            "columns": [column["name"] for column in record.get("columns") or []],
            "shown": shown or {},
        }
        for path, record in records
        for name, shown in ((record.get("annotations") or {}).get("queria", {}).get("metrics") or {}).items()
    ]


def problems(number: dict) -> list[str]:
    shown, columns = number["shown"], number["columns"]
    time = shown.get("time") or {}
    named = [by["column"] for key in ("by", "rollup") for by in by_columns(shown, key)]
    return [
        *(["no metric of this name in metrics:"] if not number["metric"] else []),
        *(f"agg is not read: {agg}" for agg in [(number["metric"] or {}).get("agg")] if agg and agg not in AGGREGATES),
        *(f"{key} needs ja and en" for key in ("title", "unit") if not {"ja", "en"} <= set(shown.get(key) or {})),
        *(["time needs a column or a label"] if not (time.get("column") or time.get("label")) else []),
        *([f"time.column is not a column: {time['column']}"] if time.get("column") and time["column"] not in columns else []),
        *(f"by or rollup is not a column: {column}" for column in named if column not in columns),
        *(f"default is not in by or rollup: {column}" for column in shown.get("default") or {} if column not in named),
        *(["chart is empty"] if not shown.get("chart") else []),
        *(f"chart is not one of {', '.join(CHARTS)}: {chart}" for chart in shown.get("chart") or [] if chart not in CHARTS),
    ]


def value(metric: dict) -> str:
    """The metric as SQL. A metric without `agg` holds the whole expression (a ratio of two sums)."""
    return AGGREGATES[metric["agg"]].format(metric["expr"]) if metric.get("agg") else metric["expr"]


def quoted(text: object) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def sql(number: dict) -> str:
    """One row per period, per value of the `by` columns that `default` leaves open, and per height of `rollup`."""
    shown, time = number["shown"], number["shown"].get("time") or {}
    fixed = shown.get("default") or {}
    open_by = [by for by in by_columns(shown) if by["column"] not in fixed]
    heights = [by for by in by_columns(shown, "rollup") if by["column"] not in fixed]
    periods = [
        *([f"{time['column']} AS period"] if time.get("column") else []),
        *([f"{time['label']} AS period_label"] if isinstance(time.get("label"), str) else []),
    ]
    keys = [*(part for by in [*heights, *open_by] for part in parts(by)), *periods]
    conditions = [
        *([f"({shown['where']})"] if shown.get("where") else []),
        *(f"{column} = {quoted(wanted)}" for column, wanted in fixed.items()),
    ]
    groups = [
        *(part for by in open_by for part in parts(by)),
        *(part.split(" AS ")[0] for part in periods),
        *([f"ROLLUP({', '.join('(' + ', '.join(parts(by)) + ')' for by in heights)})"] if heights else []),
    ]
    return "\n".join(
        [
            f"SELECT {', '.join([*keys, value(number['metric']) + ' AS value'])}",
            f"FROM {number['table']}",
            *([f"WHERE {' AND '.join(conditions)}"] if conditions else []),
            *([f"GROUP BY {', '.join(groups)}"] if groups else []),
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


def run(statement: str) -> list[dict]:
    done = subprocess.run(
        ["uvx", "queria", "sql", statement, "--format", "json"], capture_output=True, text=True, check=True
    )
    return json.loads(done.stdout)


def main(argv: list[str]) -> int:
    command, repo = argv[1], Path(argv[2] if len(argv) > 2 else ".")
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
