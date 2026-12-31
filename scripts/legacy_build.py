# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3==1.45.7", "duckdb==2.0.1", "fdl-cli==0.50.2", "pyyaml>=6,<7"]
# ///
"""Compatibility for releases that provide no Python build API."""


def start(working, *, data, published, source):
    from fdl import catalog

    if source is None:
        catalog.create(working, alias="lake", data_path=f"{data}/")
    else:
        catalog.pin_files(source, published)
        catalog.convert(source, working, data_path=f"{data}/")


def freeze(working, frozen, *, published):
    """Convert the build's catalog to the one that fdl commits. Returns its tables."""
    from fdl import catalog

    catalog.convert(working, frozen, data_path="tables/")
    catalog.set_data_path(frozen, "tables/")
    catalog.unpin_files(frozen, published)
    if absolute := catalog.absolute_paths(frozen):
        raise RuntimeError(f"{len(absolute)} data files are outside the dataset, such as {absolute[0].path}")
    end_deletes(frozen)
    catalog.fill_column_stats(frozen)
    tables = catalog.table_files(frozen, catalog.last_snapshot(working))
    return {
        name: [f["path"] for f in table["files"]] +
              [f["deletes"]["path"] for f in table["files"] if f.get("deletes")]
        for name, table in tables.items()
    }


def end_deletes(frozen):
    """End the delete files of data files that have ended. DuckLake leaves them open when the
    last rows of a data file are deleted, and fdl does not commit a table with such a file."""
    import duckdb

    with duckdb.connect(str(frozen)) as con:
        con.execute(
            "UPDATE ducklake_delete_file AS x SET end_snapshot = greatest(d.end_snapshot, x.begin_snapshot) "
            "FROM ducklake_data_file AS d "
            "WHERE d.data_file_id = x.data_file_id AND x.end_snapshot IS NULL AND d.end_snapshot IS NOT NULL"
        )


def same_contents(working, since, *, data, setup):
    from fdl import catalog

    try:
        return catalog.same_contents(working, since, data_path=f"{data.resolve()}/", setup=setup)
    except catalog.CatalogError as exc:
        raise RuntimeError(str(exc)) from exc


if __name__ == "__main__":
    import build_v2
    build_v2.main()
