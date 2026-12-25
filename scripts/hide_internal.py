"""Hide the tables the pipelines keep for themselves from the lists and search on Queria.

README.md「変わった単位だけの取り込み」. Tables in a schema whose name starts with _ (the
_source tables ingest.py fills, with _units and _source_files) hold the fetched rows the
models read. build-fdl.sh runs this after `tabledoc load`, which writes no row for a table
without a description: each such table gets a row with `hidden` true in _tabledoc.tables, and
fdl makes no profile of it. A table the dataset describes is left as its description says.

Usage: python hide_internal.py <working catalog>
The catalog is attached with FDL_DATA_PATH, as profiles.yml does.
"""

from __future__ import annotations

import os
import subprocess
import sys

DESCRIBED = "_tabledoc"
#: The descriptions earlier versions held, which build-fdl.sh drops.
OWN = (DESCRIBED, "_meta", "_queria")


def hide(con, catalog: str = "lake") -> list[str]:
    """Write the rows into ``catalog`` and return the hidden tables (schema.table)."""
    found = con.execute(
        f"""
        SELECT t.table_schema, t.table_name
        FROM information_schema.tables t
        WHERE t.table_catalog = ? AND starts_with(t.table_schema, '_') AND NOT list_contains(?, t.table_schema)
          AND NOT EXISTS (
            SELECT 1 FROM {catalog}.{DESCRIBED}.tables d
            WHERE lower(d.schema_name) = lower(t.table_schema) AND lower(d.table_name) = lower(t.table_name)
          )
        ORDER BY ALL
        """,
        [catalog, list(OWN)],
    ).fetchall()
    if found:
        con.executemany(
            f"INSERT INTO {catalog}.{DESCRIBED}.tables (schema_name, table_name, hidden) VALUES (?, ?, true)", found
        )
    return [f"{schema}.{name}" for schema, name in found]


def main(working: str) -> None:
    import duckdb

    from fdl_read import refresh

    con = duckdb.connect()
    con.execute("INSTALL ducklake; LOAD ducklake; INSTALL sqlite; LOAD sqlite; INSTALL httpfs; LOAD httpfs")
    refresh(con)
    con.execute(
        f"ATTACH 'ducklake:{working}' AS lake (DATA_PATH '{os.environ['FDL_DATA_PATH']}', OVERRIDE_DATA_PATH true, "
        "META_TYPE 'sqlite', DATA_INLINING_ROW_LIMIT 0)"
    )
    hidden = hide(con)
    con.close()
    for name in hidden:
        subprocess.run(["fdl", "table", working, name, "--no-profile"], check=True, stdout=subprocess.DEVNULL)
    if hidden:
        print(f"hidden from the lists on Queria: {', '.join(hidden)}")


if __name__ == "__main__":
    main(sys.argv[1])
