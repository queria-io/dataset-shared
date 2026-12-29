"""Stop a build whose tables lost many of their rows or values since the last version.

README.md「行や値が大きく減ったとき」. A build can succeed while a table comes out
nearly empty: an upstream file with only a header, a changed column name, a join that
matches nothing. build-fdl.sh copies the working catalog before the build (`copy`) and
compares the catalog after the build with the copy (`check`), from DuckLake's own
statistics (the rows of each data file and the nulls of each column), so no data file is
read. It is a copy and not a snapshot of the working catalog: fdl push writes that file
again, and a build that saves what it fetched (ingest.py) pushes in the middle.

A table fails when
- it held rows before and holds fewer than 80% of them now, or
- a column's share of nulls rose by more than 20 points and it holds fewer values than
  before. Rows added without a value in the column lose nothing, so they do not count.

A table that held fewer than 100 rows fails only when it comes out empty: one row
more or less (a list of downloaded files, a code list) moves its shares too far to tell
a loss from an ordinary update.

A table the build dropped, a new table and a new column are not compared.

FDL_ALLOW_SHRINK names the tables that may shrink in this build, as `schema.table`
separated by spaces, or `*` for every table.

Usage: python check_shrink.py copy            prints the path of the copy
       python check_shrink.py check <copy>
       python check_shrink.py snapshot        prints the number of the catalog's last snapshot
The catalog is the SQLite file FDL_WORKING names.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile

ROWS_KEPT = 0.8
NULLS_ADDED = 0.2
SMALL = 100

Stats = dict[str, tuple[int, dict[str, int]]]

LIVE = "{0}.begin_snapshot <= :s AND ({0}.end_snapshot IS NULL OR {0}.end_snapshot > :s)"

QUERY = f"""
WITH f AS (SELECT * FROM ducklake_data_file AS f WHERE {LIVE.format("f")}),
r AS (SELECT table_id, sum(record_count) AS n FROM f GROUP BY table_id),
d AS (
    -- A data file whose rows are all deleted leaves the catalog, and its delete file stays:
    -- only the deletes of the files still in the table count.
    SELECT d.table_id, sum(d.delete_count) AS n FROM ducklake_delete_file AS d
    JOIN f USING (data_file_id)
    WHERE {LIVE.format("d")} GROUP BY d.table_id
),
c AS (
    SELECT st.table_id, st.column_id, sum(st.null_count) AS nulls, count(st.null_count) AS known, count(*) AS files
    FROM ducklake_file_column_stats AS st JOIN f USING (data_file_id)
    GROUP BY st.table_id, st.column_id
)
SELECT s.schema_name || '.' || t.table_name, col.column_name,
       coalesce(r.n, 0) - coalesce(d.n, 0),
       CASE WHEN c.known = c.files THEN c.nulls END
FROM ducklake_table AS t
JOIN ducklake_schema AS s ON s.schema_id = t.schema_id AND {LIVE.format("s")}
LEFT JOIN r ON r.table_id = t.table_id
LEFT JOIN d ON d.table_id = t.table_id
LEFT JOIN ducklake_column AS col
    ON col.table_id = t.table_id AND col.parent_column IS NULL AND {LIVE.format("col")}
LEFT JOIN c ON c.table_id = t.table_id AND c.column_id = col.column_id
WHERE {LIVE.format("t")}
"""


def stats(con: sqlite3.Connection, snapshot: int) -> Stats:
    """Each table's rows and each of its columns' nulls (where every file records them) at a snapshot."""
    out: Stats = {}
    for table, column, rows, nulls in con.execute(QUERY, {"s": snapshot}):
        columns = out.setdefault(table, (rows, {}))[1]
        if column is not None and nulls is not None:
            columns[column] = nulls
    return out


def shrunk(before: Stats, after: Stats, allowed: set[str]) -> list[str]:
    """What the build lost, one line each. Tables in ``allowed`` (or ``*``) and schemas starting with _ are skipped."""
    found = []
    for table, (rows, nulls) in sorted(before.items()):
        if table.startswith("_") or table in allowed or "*" in allowed or table not in after or not rows:
            continue
        now_rows, now_nulls = after[table]
        if now_rows < rows * ROWS_KEPT and (rows >= SMALL or not now_rows):
            found.append(f"{table}: {rows} rows -> {now_rows} rows")
            continue
        if rows < SMALL:
            continue
        for column, was in sorted(nulls.items()):
            if column not in now_nulls or not now_rows:
                continue
            share, now_share = was / rows, now_nulls[column] / now_rows
            if now_share - share > NULLS_ADDED and now_rows - now_nulls[column] < rows - was:
                found.append(f"{table}.{column}: {share:.0%} null -> {now_share:.0%} null")
    return found


def connect(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def copy(path: str) -> str:
    """Copy the catalog at ``path`` into a new folder. Returns the path of the copy."""
    target = os.path.join(tempfile.mkdtemp(), "before.sqlite")
    with connect(path) as source, sqlite3.connect(target) as held:
        source.backup(held)
    return target


def last_snapshot(con: sqlite3.Connection) -> int:
    return con.execute("SELECT max(snapshot_id) FROM ducklake_snapshot").fetchone()[0]


def main(argv: list[str]) -> None:
    working = os.environ["FDL_WORKING"]
    if argv == ["copy"]:
        print(copy(working))
        return
    if argv == ["snapshot"]:
        print(last_snapshot(connect(working)))
        return
    before, after = (stats(con, last_snapshot(con)) for con in map(connect, (argv[1], working)))
    found = shrunk(before, after, set(os.environ.get("FDL_ALLOW_SHRINK", "").split()))
    if found:
        for line in found:
            print(f"::error::{line}")
        sys.exit(
            "the build lost many of the rows or values of the tables above, so it is not published. "
            "If the loss is meant, build again with FDL_ALLOW_SHRINK naming the tables "
            "(README.md「行や値が大きく減ったとき」)"
        )


if __name__ == "__main__":
    if sys.argv[1:] not in (["copy"], ["snapshot"]) and not (len(sys.argv) == 3 and sys.argv[1] == "check"):
        sys.exit(__doc__)
    main(sys.argv[1:])
