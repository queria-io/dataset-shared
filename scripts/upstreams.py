"""Record which other datasets, and which of their tables, a dataset is built from.

dbt does not know them: the SQL names a table of another dataset by the alias that
profiles.yml attaches it under, as `<alias>.<schema>.<table>`. FDL v2 takes them from
`fdl:upstreams` in datapackage.json and from the sources in dbt's manifest.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import describe_v2
import duckdb
import yaml

UPSTREAMS = "fdl:upstreams"
DEFINITIONS = "fdl:definitions"
DATASET = re.compile(r"https://data\.queria\.io/datasets/[a-z0-9_-]+/[a-z0-9_-]+/")
ENV_VAR = re.compile(r"""\{\{\s*env_var\(\s*(['"])(\w+)\1\s*(?:,\s*(['"])(.*?)\3\s*)?\)\s*\}\}""")


def rendered(text):
    """`text` with each `{{ env_var('NAME', 'default') }}` replaced, as dbt does."""
    return ENV_VAR.sub(lambda found: os.environ.get(found[2], found[4] or ""), text)


def attached(profiles, own):
    """Alias -> URL of the datasets on Queria that dbt attaches, without the dataset itself."""
    if not Path(profiles).is_file():
        return {}
    found = {}
    for profile in (yaml.safe_load(Path(profiles).read_text()) or {}).values():
        outputs = profile.get("outputs") if isinstance(profile, dict) else None
        for target in (outputs or {}).values():
            for attach in target.get("attach") or []:
                url = DATASET.search(rendered(str(attach.get("path"))))
                if url and url[0] != own and attach.get("alias"):
                    found[attach["alias"]] = url[0]
    return found


def pin(run, path, candidates):
    """Note the versions of the datasets that `path`, a datapackage.json, names and of the
    candidates, with `run`, which runs `fdl pin`. A candidate that others cannot read as
    FDL v2 is left out. The file is as it was afterwards."""
    source = path.read_bytes()
    package = json.loads(source)
    given = package.get(UPSTREAMS) or {}
    candidates = {name: url for name, url in candidates.items() if name not in given}

    def tried(upstreams):
        if not upstreams and not package.get(DEFINITIONS):
            return
        path.write_text(json.dumps(package | {UPSTREAMS: upstreams}))
        run()

    def readable(name):
        try:
            tried(given | {name: candidates[name]})
        except subprocess.CalledProcessError:
            print(f"::warning::{candidates[name]} cannot be read as FDL v2: the version will not name it as an upstream")
            return False
        return True

    try:
        try:
            tried(given | candidates)
        except subprocess.CalledProcessError:
            if not candidates:
                raise
            tried(given | {name: url for name, url in candidates.items() if readable(name)})
    finally:
        path.write_bytes(source)


def pinned(state):
    """Alias -> URL of what `pin` noted in the folder `.fdl`."""
    path = Path(state) / "upstreams.json"
    noted = json.loads(path.read_bytes()) if path.is_file() else {}
    return {name: entry["url"] for name, entry in noted.items() if name != DEFINITIONS}


def add_reads(manifest, upstreams):
    """Add the tables of the upstreams that the compiled SQL of dbt's models reads to what
    the models depend on."""
    with duckdb.connect() as con:
        for node in manifest["nodes"].values():
            sql = node.get("compiled_code")
            if node.get("resource_type") != "model" or node.get("language") == "python" or not sql:
                continue
            (tree,) = con.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()
            tables = describe_v2.base_tables(json.loads(tree), frozenset())
            nodes = node.setdefault("depends_on", {}).setdefault("nodes", [])
            nodes += sorted({".".join(table) for table in tables if table[0] in upstreams} - set(nodes))


def declare(manifest, upstreams):
    """Make sources of the tables of the upstreams that models depend on, as
    `<alias>.<schema>.<table>`. Returns the upstreams that are used."""
    used = {}
    for node in manifest["nodes"].values():
        for name in (node.get("depends_on") or {}).get("nodes", []):
            alias, _, rest = name.partition(".")
            schema, _, table = rest.partition(".")
            if alias in upstreams and table:
                source = {"resource_type": "source", "database": alias, "schema": schema, "identifier": table}
                manifest.setdefault("sources", {})[name] = source
                used[alias] = upstreams[alias]
    return used
