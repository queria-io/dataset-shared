"""List the dbt tests a build ran, from dbt's manifest and run results.

Usage:
  python checks.py target/manifest.json target/run_results.json > checks.json

Each check is one dbt test: its name, the description (the comment lines at the top
of its SQL), the tables it reads, whether it passed, how long it took and the SQL
that ran. A test returns the rows that break a rule, so no rows means it passed.
Tests the build did not run are left out.
"""

from __future__ import annotations

import json
import sys


def description(sql: str) -> str:
    """The leading ``--`` comment lines of a test, without the markers."""
    lines = sql.lstrip().splitlines()
    count = next((i for i, line in enumerate(lines) if not line.startswith("--")), len(lines))
    return "\n".join(line[2:].strip() for line in lines[:count]).strip()


def table(node: dict) -> str:
    return f"{node['schema']}.{node.get('alias') or node['name']}"


def tables(test: dict, nodes: dict) -> list[str]:
    """The tables a test reads: its models that are written as tables or views."""
    models = (nodes.get(key) for key in test.get("depends_on", {}).get("nodes", []))
    return sorted(
        table(model)
        for model in models
        if model and model.get("resource_type") == "model" and model.get("config", {}).get("materialized") != "ephemeral"
    )


def check(test: dict, result: dict, nodes: dict) -> dict:
    sql = test.get("raw_code") or ""
    return {
        "name": test["name"],
        "description": description(sql),
        "tables": tables(test, nodes),
        "status": result["status"],
        "seconds": round(result.get("execution_time") or 0, 2),
        "sql": test.get("compiled_code") or sql,
    }


def checks(manifest: dict, run_results: dict) -> list[dict]:
    nodes = manifest.get("nodes", {})
    return sorted(
        (
            check(nodes[result["unique_id"]], result, nodes)
            for result in run_results.get("results", [])
            if nodes.get(result["unique_id"], {}).get("resource_type") == "test"
        ),
        key=lambda found: found["name"],
    )


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as file:
        return json.load(file)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    json.dump({"checks": checks(load(sys.argv[1]), load(sys.argv[2]))}, sys.stdout, ensure_ascii=False, indent=2)
