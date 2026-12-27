"""Stop a build whose version would lose what the last version says of its tables.

README.md「説明や表が消えたとき」. The description is written again for every version, so a
build that hands tabledoc an incomplete manifest publishes good data without its titles,
descriptions or SQL. build-fdl.sh takes the working catalog's snapshot after the clone
(check_shrink.py snapshot) and runs this after `tabledoc load`.

The build fails when
- a table that is still there lost its description, or those of all its columns, in a language it had;
- half or more of the tables that had SQL and are still there lost it (one model that
  became a Python model is an ordinary change); or
- a table is gone and the code of this build is older than the code of the last version.
  With newer code, a table that is gone was removed or renamed.

Schemas starting with _ are not compared. FDL_ALLOW_SHRINK names the tables that may lose
these in this build, as check_shrink.py reads it.

Usage: python check_description.py <snapshot> [<commit the last version was built from>]
The catalog is the SQLite file FDL_WORKING names, attached with FDL_DATA_PATH.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import NamedTuple

SQL_LOST = 0.5
#: The language tabledoc gives a text written without one.
UNKNOWN = "und"
HELP = (
    "the version would lose what the last one says of the tables above, so it is not published. "
    "If the loss is meant, build again with FDL_ALLOW_SHRINK naming the tables "
    "(README.md「説明や表が消えたとき」)"
)
TABLES = "SELECT table_schema, table_name FROM information_schema.tables WHERE table_catalog = 'lake'"


class Described(NamedTuple):
    tables: set[str]
    #: (table, language) with a title or description of the table, and with one of any column
    texts: set[tuple[str, str]]
    columns: set[tuple[str, str]]
    sql: set[str]


def described(con) -> Described | None:
    """What the catalog attached as lake says of its tables, or None when it holds no _tabledoc."""
    import duckdb

    def rows(query: str) -> set:
        return set(con.execute(query).fetchall())

    text = """SELECT schema_name || '.' || table_name, language FROM lake._tabledoc.descriptions
        WHERE table_name <> '' AND schema_name NOT LIKE '\\_%' ESCAPE '\\'
          AND coalesce(title, description) IS NOT NULL AND column_name"""
    try:
        return Described(
            {f"{schema}.{name}" for schema, name in rows(TABLES) if not schema.startswith("_")},
            rows(f"{text} = ''"),
            rows(f"{text} <> ''"),
            {
                name
                for (name,) in rows(
                    """SELECT schema_name || '.' || table_name FROM lake._tabledoc.tables
                    WHERE sql IS NOT NULL AND schema_name NOT LIKE '\\_%' ESCAPE '\\'"""
                )
            },
        )
    except (duckdb.CatalogException, duckdb.BinderException):  # none, or an earlier layout of it
        return None


def described_in(manifest: dict) -> Described:
    """What the manifest of an FDL v2 commit says of its tables."""

    def languages(entry: dict) -> set[str]:
        texts = (entry.get(key) for key in ("title", "description"))
        return {
            language
            for text in texts
            if text
            for language in (text if isinstance(text, dict) else {manifest.get("language") or UNKNOWN: text})
        }

    tables = {
        r["name"]: r for r in manifest["resources"] if "fdl:files" in r and not r["name"].startswith("_")
    }
    return Described(
        set(tables),
        {(name, language) for name, table in tables.items() for language in languages(table)},
        {
            (name, language)
            for name, table in tables.items()
            for field in table["schema"]["fields"]
            for language in languages(field)
        },
        {name for name, table in tables.items() if table.get("fdl:sql")},
    )


def lost(before: Described, after: Described, allowed: set[str], older_code: bool) -> list[str]:
    """What the version would lose, one line each."""
    if "*" in allowed:
        return []
    kept = after.tables - allowed
    texts = [
        f"{table}: lost its {what} ({language})"
        for what, was, now in (
            ("description", before.texts, after.texts),
            ("columns' descriptions", before.columns, after.columns),
        )
        for table, language in sorted(was - now)
        # A text without a language (und) that got one is not lost.
        if table in kept and not (language == UNKNOWN and any(name == table for name, _ in now))
    ]
    had = before.sql & kept
    without = sorted(had - after.sql)
    sql = [f"{table}: lost its SQL" for table in without] if without and len(without) >= len(had) * SQL_LOST else []
    gone = sorted(before.tables - after.tables - allowed) if older_code else []
    return texts + sql + [f"{table}: is gone, and this build's code is older than the last version's" for table in gone]


def is_older(built: str) -> bool:
    """Whether the checkout was committed before ``built``. False when git cannot tell."""

    def git(*args: str) -> str | None:
        done = subprocess.run(["git", *args], capture_output=True, text=True)
        return done.stdout.strip() if done.returncode == 0 else None

    if not built:
        return False
    # A shallow checkout (actions/checkout fetches one commit) lacks it.
    if git("cat-file", "-e", f"{built}^{{commit}}") is None:
        git("fetch", "--quiet", "--depth=1", "origin", built)
    times = [git("show", "-s", "--format=%ct", commit) for commit in ("HEAD", built)]
    return None not in times and int(times[0]) < int(times[1])


def main(argv: list[str]) -> None:
    import duckdb

    from fdl_read import refresh

    snapshot = int(argv[0])
    con = duckdb.connect()
    con.execute("INSTALL ducklake; LOAD ducklake; INSTALL sqlite; LOAD sqlite; INSTALL httpfs; LOAD httpfs")
    refresh(con)
    options = (
        f"DATA_PATH '{os.environ['FDL_DATA_PATH']}', OVERRIDE_DATA_PATH true, "
        "META_TYPE 'sqlite', DATA_INLINING_ROW_LIMIT 0, READ_ONLY"
    )
    states = []
    for at in (f", SNAPSHOT_VERSION {snapshot}", ""):
        con.execute(f"ATTACH 'ducklake:{os.environ['FDL_WORKING']}' AS lake ({options}{at})")
        states.append(described(con))
        con.execute("DETACH lake")
    before, after = states
    if before is None or after is None:
        return
    found = lost(
        before,
        after,
        set(os.environ.get("FDL_ALLOW_SHRINK", "").split()),
        is_older(argv[1] if len(argv) > 1 else ""),
    )
    if found:
        for line in found:
            print(f"::error::{line}")
        sys.exit(HELP)


if __name__ == "__main__":
    main(sys.argv[1:])
