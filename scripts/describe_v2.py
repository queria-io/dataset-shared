"""Write the description a published v1 catalog holds as the source files of FDL v2."""

import json


DATASET = ("homepage", "repository", "language", "update_frequency")
# The code systems of Japan that v1 descriptions name without the country.
JAPAN = {"prefecture", "city", "town", "small_area", "mesh", "postal_code", "legal_entity"}


def rows(catalog, data):
    """The tables of `_tabledoc`, whose files are in the folder `data`, as lists of dicts,
    and for each view of the catalog the tables that it reads."""
    import duckdb

    con = duckdb.connect()
    con.execute("INSTALL ducklake; LOAD ducklake; INSTALL sqlite; LOAD sqlite")
    con.execute(f"ATTACH 'ducklake:{catalog}' AS l (READ_ONLY, DATA_PATH '{data}/', OVERRIDE_DATA_PATH true)")
    names = con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE database_name = 'l' AND schema_name = '_tabledoc'"
    ).fetchall()
    found = {}
    for (name,) in names:
        cursor = con.execute(f'SELECT * FROM l._tabledoc."{name}"')
        keys = [c[0] for c in cursor.description]
        found[name] = [dict(zip(keys, row)) for row in cursor.fetchall()]
    con.execute(f"ATTACH '{catalog}' AS m (READ_ONLY)")
    selects = con.execute(
        """SELECT s.schema_name, v.view_name, v.sql
        FROM m.ducklake_view v JOIN m.ducklake_schema s USING (schema_id) WHERE v.end_snapshot IS NULL"""
    ).fetchall()
    views = {(schema, view): read_by(con, schema, sql) for schema, view, sql in selects}
    con.close()
    if not found.get("dataset"):
        raise ValueError("The catalog has no _tabledoc description")
    return found, views


def read_by(con, schema, sql):
    """The tables that a view of the schema reads, as `<schema>.<table>`, and with the catalog
    in front if it is another one."""
    sql = sql.replace("{DUCKLAKE_CATALOG}", "l")  # How DuckLake writes its own name.
    # The syntax tree, since looking the names up fails for `JOIN ... USING` and the like.
    tree = json.loads(con.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()[0])
    names = {}
    for catalog, own, table in base_tables(tree, frozenset()):
        names[".".join([*([catalog] if catalog not in ("", "l") else []), own or schema, table])] = None
    return list(names)


def base_tables(node, ctes):
    """The tables in a syntax tree, without the names that `WITH` gives."""
    if isinstance(node, list):
        for item in node:
            yield from base_tables(item, ctes)
    elif isinstance(node, dict):
        for cte in (node.get("cte_map") or {}).get("map", []):
            name = cte["key"].lower()
            # Only a recursive one reads itself.
            recursive = '"RECURSIVE_CTE_NODE"' in json.dumps(cte["value"])
            yield from base_tables(cte["value"], ctes | {name} if recursive else ctes)
            ctes = ctes | {name}
        if node.get("type") == "BASE_TABLE":
            name = (node["catalog_name"], node["schema_name"], node["table_name"])
            if any(name[:2]) or name[2].lower() not in ctes:
                yield name
        for key, value in node.items():
            if key != "cte_map":
                yield from base_tables(value, ctes)


def place(row):
    return tuple(row.get(k) or "" for k in ("schema_name", "table_name", "column_name"))


def documents(found):
    """The files that belong to the dataset, a schema or a table: those in its folder.
    FDL v2 finds the README.md of the dataset and the files that a document links to."""
    image = next((r["value"] for r in found["dataset"] if r["key"] == "image"), None)
    tables = {(r["schema_name"], r["table_name"]) for r in found["tables"]}
    schemas = {(r["schema_name"], "") for r in found["schemas"]} | {(s, "") for s, _ in tables}
    out = {}
    for path in sorted(r["path"] for r in found["files"]):
        folder = tuple(path.split("/")[:-1])
        at = (*folder, "", "")[:2]
        if path in (image, "README.md") or len(folder) > 2 or at not in {("", "")} | schemas | tables:
            continue
        out.setdefault(at, []).append(path)
    return image, out


def present(row, *keys):
    return {k: row[k] for k in keys if row.get(k) not in (None, "", False)}


def convert(found, views):
    """The dataset's properties, and the other source files by path."""
    listed = views.keys() - {(r["schema_name"], r["table_name"]) for r in found["tables"] if r["hidden"]}
    if listed:
        names = ", ".join(sorted(map(".".join, listed)))
        raise ValueError(f"FDL v2 does not distribute views, make them tables: {names}")
    values = {r["key"]: r["value"] for r in found["dataset"]}
    texts = {}
    seen = set()
    for row in found["descriptions"]:
        # Older catalogs can contain the same description twice. Never pick
        # a winner when the texts disagree.
        identity = tuple(sorted(row.items()))
        if identity in seen:
            continue
        seen.add(identity)
        for key in ("title", "description"):
            if row[key]:
                words = texts.setdefault(place(row), {}).setdefault(key, {})
                if row["language"] in words:
                    raise ValueError(f"{'.'.join(place(row))} has two texts for {key}")
                words[row["language"]] = row[key]
    for table, key, column in (("topics", "topics", "topic"), ("synonyms", "synonyms", "synonym")):
        for row in found[table]:
            texts.setdefault(place(row), {}).setdefault(key, {}).setdefault(row["language"], []).append(row[column])

    licenses = {
        r["id"]: {
            "id": r["id"],
            **{k: v for k, v in r.items() if k != "id" and v is not None},
        }
        for r in found["licenses"]
    }
    sources = {r["id"]: present(r, "id", "title", "url") for r in found["sources"]}

    def ordered(table, column, at):
        own = [r for r in found[table] if (r["schema_name"], r["table_name"]) == at]
        return [r[column] for r in sorted(own, key=lambda r: r["position"])]

    def details(at, start, end):
        out = {
            "licenses": [licenses.get(i, {"id": i}) for i in ordered("table_licenses", "license_id", at)],
            "sources": [sources.get(i, {"id": i}) for i in ordered("table_sources", "source_id", at)],
            "spatial_coverage": ordered("table_areas", "area", at),
            "temporal_coverage": {k: v for k, v in (("start", start), ("end", end)) if v},
        }
        return {k: v for k, v in out.items() if v}

    image, papers = documents(found)

    def listed_documents(at):
        return {"documents": papers[at]} if at in papers else {}

    roles = {}
    for row in found["contributor_roles"]:
        roles.setdefault(row["contributor_id"], []).append(row["role"])
    contributors = [
        {**present(r, "id", "title", "url"), **({"roles": sorted(roles[r["id"]])} if r["id"] in roles else {})}
        for r in sorted(found["contributors"], key=lambda r: r["position"])
    ]
    package = {
        "name": values["name"],
        **texts.get(("", "", ""), {}),
        **{k: values[k] for k in DATASET if values.get(k)},
        **details(("", ""), values.get("temporal_start"), values.get("temporal_end")),
        **({"contributors": contributors} if contributors else {}),
        **({"image": image} if image else {}),
        **listed_documents(("", "")),
    }

    files = {}
    with_tables = {r["schema_name"] for r in found["tables"] if (r["schema_name"], r["table_name"]) not in views}
    for row in found["schemas"]:
        name = row["schema_name"]
        if name not in with_tables:
            continue
        record = dict(texts.get((name, "", ""), {}))
        if row.get("hidden") is not None:
            record["hidden"] = row["hidden"]
        record.update(listed_documents((name, "")))
        if record:
            files[f"schemas/{name}.fdl.yml"] = {"schema": name, **record}

    columns = {}
    for row in found["columns"]:
        at = row["schema_name"], row["table_name"]
        name = row["column_name"]
        if columns.setdefault(at, {}).setdefault(name, row) != row:
            raise ValueError(f"{'.'.join(at)}.{name} has two column definitions")
    for at in texts:
        if at[2]:
            columns.setdefault(at[:2], {}).setdefault(at[2], {})
    metrics = {}
    for row in found["metrics"]:
        metric = {"name": row["metric_name"], **present(row, "agg", "expr", "description")}
        metrics.setdefault((row["schema_name"], row["table_name"]), []).append(metric)
    for row in found["tables"]:
        at = (row["schema_name"], row["table_name"])
        if at in views:
            continue
        own = columns.get(at, {})
        key = [(c["key_position"], n) for n, c in own.items() if c.get("key_position") is not None]
        described = []
        for name, column in own.items():
            record = {
                **texts.get((*at, name), {}),
                **present(column, "entity", "dimension", "granularity", "asset"),
            }
            if record.get("entity") in JAPAN:
                record["entity"] = f"jp.{record['entity']}"
            if record:
                described.append({"name": name, **record})
        record = {
            **texts.get((*at, ""), {}),
            **({"hidden": True} if row["hidden"] else {}),
            **({"primary_key": [name for _, name in sorted(key)]} if key else {}),
            **details(at, row["temporal_start"], row["temporal_end"]),
            **({"columns": described} if described else {}),
            **({"metrics": metrics[at]} if at in metrics else {}),
            **listed_documents(at),
        }
        if record:
            files["descriptions/{}/{}.fdl.yml".format(*at)] = {
                "table": ".".join(at),
                **record,
            }
    # FDL v2 takes a table's source file, its SQL and the tables that it is built from out
    # of a dbt manifest. A view is not distributed, so the tables that it reads stand for it.
    # `table_dependencies` has none for views.
    reads = {}
    for row in found["table_dependencies"]:
        reads.setdefault((row["schema_name"], row["table_name"]), []).append(row["depends_on"])
    models = {}
    for row in found["tables"]:
        at = (row["schema_name"], row["table_name"])
        models[".".join(at).lower()] = {
            "resource_type": "model",
            "schema": at[0],
            "name": at[1],
            **({"original_file_path": row["source_path"]} if row["source_path"] else {}),
            **({"compiled_code": row["sql"]} if row.get("sql") else {}),
            "config": {"materialized": "ephemeral" if at in views else "table"},
            "depends_on": {"nodes": sorted(name.lower() for name in views.get(at, reads.get(at, [])))},
        }
    if models:
        package["fdl:dbt"] = {"manifest": "target/manifest.json", "sql": True}
        files["target/manifest.json"] = {"nodes": models}
    return package, files


def write(root, package, files):
    # JSON is also YAML.
    for path, record in {"datapackage.json": package, **files}.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
