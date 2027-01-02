"""Stop a build whose catalog holds a column's smallest or largest value wrongly.

README.md「統計が実際の値と違うとき」. DuckLake keeps, for each data file, the smallest and
the largest value of each column, and a reader skips the files a condition cannot match
by them. When they are wrong the query still succeeds and rows are missing from its
answer: `WHERE revenue < 0` returns nothing while the file holds negative values, and
min() and max() answer the wrong value. DuckDB 1.5.4 writes them wrongly for decimal
columns of more than 18 digits in a file with more than one row group.

build-fdl.sh runs this after the build. For each data file the build wrote, the
catalog's values are compared with the ones in the Parquet footer (the statistics of
its row groups), so no rows are read. Compared are the top-level columns of whole
numbers, floating point numbers, decimals and dates. A column whose footer has a row
group without statistics is not compared, and neither is a file that cannot be read
(a warning is printed). Files the build uploaded while it was still running (ingest.py)
are read from FDL_REMOTE with the token of fdl_read.py.

Usage: python check_stats.py check <copy>
<copy> is a copy of the catalog from before the build (check_shrink.py copy): the files it
lacks are the ones the build wrote. The catalog is the SQLite file FDL_WORKING names, and
the files are under FDL_DATA_PATH.
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
from collections.abc import Callable

import duckdb

TYPES = {
    "int8": "TINYINT",
    "int16": "SMALLINT",
    "int32": "INTEGER",
    "int64": "BIGINT",
    "uint8": "UTINYINT",
    "uint16": "USMALLINT",
    "uint32": "UINTEGER",
    "uint64": "UBIGINT",
    "float32": "FLOAT",
    "float64": "DOUBLE",
    "date": "DATE",
}
DECIMAL = re.compile(r"decimal\(\d+,\s*\d+\)")

FILES = """
SELECT f.data_file_id, s.schema_name || '.' || t.table_name,
       CASE WHEN f.path_is_relative
            THEN CASE WHEN t.path_is_relative
                      THEN CASE WHEN s.path_is_relative THEN :root ELSE '' END || coalesce(s.path, '')
                      ELSE '' END || coalesce(t.path, '')
            ELSE '' END || f.path
FROM ducklake_data_file AS f
JOIN ducklake_table AS t ON t.table_id = f.table_id AND t.end_snapshot IS NULL
JOIN ducklake_schema AS s ON s.schema_id = t.schema_id AND s.end_snapshot IS NULL
WHERE f.end_snapshot IS NULL
ORDER BY 2, 1
"""

COLUMNS = """
SELECT c.column_name, c.column_type, st.min_value, st.max_value
FROM ducklake_file_column_stats AS st
JOIN ducklake_data_file AS f ON f.data_file_id = st.data_file_id
JOIN ducklake_column AS c
    ON c.table_id = f.table_id AND c.column_id = st.column_id
    AND c.end_snapshot IS NULL AND c.parent_column IS NULL
WHERE st.data_file_id = ? AND st.min_value IS NOT NULL AND st.max_value IS NOT NULL
"""

# The footer's smallest and largest value of each column, where every row group that
# holds a value has statistics.
FOOTER = """
SELECT path_in_schema, min(try_cast(stats_min_value AS {type})), max(try_cast(stats_max_value AS {type}))
FROM parquet_metadata(?)
GROUP BY path_in_schema
HAVING count(*) FILTER (
    WHERE (stats_min_value IS NULL OR stats_max_value IS NULL) AND stats_null_count IS DISTINCT FROM num_values
) = 0
"""


def sql_type(column_type: str) -> str | None:
    """The DuckDB type a DuckLake column type is compared in, or None when it is not compared."""
    return TYPES.get(column_type) or (column_type if DECIMAL.fullmatch(column_type) else None)


def wrong(con: duckdb.DuckDBPyConnection, path: str, columns: list[tuple[str, str, str, str]]) -> list[str]:
    """The columns of one file whose values in the catalog differ from the footer's, one line each."""
    found = []
    by_type: dict[str, list[tuple[str, str, str]]] = {}
    for name, column_type, low, high in columns:
        as_type = sql_type(column_type)
        if as_type:
            by_type.setdefault(as_type, []).append((name, low, high))
    for as_type, held in by_type.items():
        footer = {name: (low, high) for name, low, high in con.execute(FOOTER.format(type=as_type), [path]).fetchall()}
        for name, low, high in held:
            if name not in footer or None in footer[name]:
                continue
            catalog = con.execute(f"SELECT try_cast(? AS {as_type}), try_cast(? AS {as_type})", [low, high]).fetchone()
            if catalog != footer[name]:
                found.append(f"{name}: the catalog says {low} to {high}, the file holds {footer[name][0]} to {footer[name][1]}")
    return found


def paths(catalog: sqlite3.Connection, root: str) -> set[str]:
    return {path for _, _, path in catalog.execute(FILES, {"root": root})}


def check(
    catalog: sqlite3.Connection,
    held: set[str],
    root: str,
    refresh: Callable[[duckdb.DuckDBPyConnection], None] = lambda _: None,
) -> tuple[list[str], list[str]]:
    """(the wrong columns, the files that could not be read) of the files not in ``held``.

    ``refresh`` is called before each file, to keep the token of the connection valid.
    """
    con = duckdb.connect()
    found, unread = [], []
    for file_id, table, path in catalog.execute(FILES, {"root": root}).fetchall():
        if path in held:
            continue
        columns = catalog.execute(COLUMNS, [file_id]).fetchall()
        refresh(con)
        try:
            lines = wrong(con, path, columns)
        except duckdb.Error as error:
            unread.append(f"{table}: {path}: {str(error).splitlines()[0]}")
            continue
        found += [f"{table}.{line} ({path})" for line in lines]
    return found, unread


def main(argv: list[str]) -> None:
    from fdl_read import refresh

    before, catalog = (sqlite3.connect(f"file:{path}?mode=ro", uri=True) for path in (argv[1], os.environ["FDL_WORKING"]))
    root = os.environ["FDL_DATA_PATH"]
    root = root if root.endswith("/") else root + "/"
    found, unread = check(catalog, paths(before, root), root, refresh)
    for line in unread:
        print(f"::warning::statistics not compared: {line}")
    if found:
        for line in found:
            print(f"::error::{line}")
        sys.exit(
            "the catalog holds the smallest or largest value of the columns above wrongly, so the build is not "
            f"published: queries with a condition on them would lose rows. The files were written by DuckDB "
            f"{duckdb.__version__}; build with another version (README.md「統計が実際の値と違うとき」)"
        )


if __name__ == "__main__":
    if not (len(sys.argv) == 3 and sys.argv[1] == "check"):
        sys.exit(__doc__)
    main(sys.argv[1:])
