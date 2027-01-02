"""Record which other datasets, and which of their tables, a dataset is built from.

dbt does not know them: the SQL names a table of another dataset by the alias that
profiles.yml attaches it under, as `<alias>.<schema>.<table>`. FDL v2 takes them from
datapackage.json and from the sources in dbt's manifest.

Current projects pin every input under dependencies. Earlier CLIs use
`fdl:dependencies` for version ranges and record versions
with `fdl lock` in fdl-lock.json. The alphas up to 2.0.0-alpha.9 name them in `fdl:upstreams`
and note the versions with `fdl pin` in .fdl/upstreams.json.
"""

import json
import os
import re
import subprocess
from functools import cache
from pathlib import Path

import describe_v2
import project_settings

UPSTREAMS = "fdl:upstreams"
DEPENDENCIES = "fdl:dependencies"
LOCK = "fdl-lock.json"
OLD = re.compile(r"\b2\.0\.0-alpha\.[1-9]$")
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
    import yaml

    for profile in (yaml.safe_load(Path(profiles).read_text()) or {}).values():
        outputs = profile.get("outputs") if isinstance(profile, dict) else None
        for target in (outputs or {}).values():
            for attach in target.get("attach") or []:
                location = attach.get("path")
                if attach.get("type") == "iceberg":
                    location = (attach.get("options") or {}).get("URI")
                url = DATASET.search(rendered(str(location)))
                if url and url[0] != own and attach.get("alias"):
                    found[attach["alias"]] = url[0]
    return found


@cache
def locks(binary):
    """Whether this fdl has the commands of 2.0.0, such as `fdl lock`."""
    version = subprocess.run([binary, "--version"], capture_output=True, text=True, check=True).stdout.strip()
    return not OLD.search(version)


@cache
def install_command(binary):
    """A development CLI changed lock to install without changing the version."""
    probe = subprocess.run([binary, "install", "--help"], capture_output=True, text=True)
    if probe.returncode not in (0, 2):
        probe.check_returncode()
    return "install" if probe.returncode == 0 and "--frozen" in probe.stdout else "lock"


@cache
def unified(binary):
    """Feature detection for prerelease builds with unchanged version numbers."""
    if not project_settings.supports_config(binary, "listing"):
        return False
    probe = subprocess.run([binary, "add", "--help"], capture_output=True, text=True, check=True)
    return "--definitions" not in probe.stdout


def for_cli(binary, package, inferred, *, detached=False):
    """Only the temporary project needs the syntax of the installed CLI."""
    if not inferred and not {DEPENDENCIES, DEFINITIONS, "dependencies"} & package.keys():
        return package
    if not detached and not unified(binary):
        if "dependencies" in package:
            raise ValueError("This dataset requires an FDL CLI with unified dependencies")
        return package
    return combined_dependencies(package)


def combined_dependencies(package):
    """Merge old declarations without silently replacing a version or alias."""
    source = package.copy()
    combined = {}
    for key in ("dependencies", DEPENDENCIES, DEFINITIONS):
        entries = source.pop(key, {})
        if not isinstance(entries, dict):
            raise ValueError(f"{key} must be a dependency map")
        for name, request in entries.items():
            if key == DEFINITIONS and isinstance(request, str) and "://" in request:
                request = {"url": request, "version": "*"}
            if combined.setdefault(name, request) != request:
                raise ValueError(f"Conflicting dependency {name}")
    return source | {"dependencies": combined}


def dependency_key(package, lock):
    if not lock:
        return UPSTREAMS
    return "dependencies" if "dependencies" in package else DEPENDENCIES


def named(package, upstreams, lock):
    """`package`, a datapackage.json, with these upstreams, as {name: URL}, beside those that
    it names, in the form that fdl reads."""
    given = package.get(dependency_key(package, lock)) or {}
    definitions = package.get(DEFINITIONS) or {}
    if lock:
        # The latest version, as the builds read it.
        def ranged(urls):
            return {name: {"url": u, "version": "*"} if isinstance(u, str) else u for name, u in urls.items()}

        upstreams, definitions = ranged(upstreams), ranged(definitions)
    found = {dependency_key(package, lock): upstreams | given, DEFINITIONS: definitions}
    return package | {key: names for key, names in found.items() if names}


def pin(run, path, candidates, lock):
    """Note the versions of the datasets that `path`, a datapackage.json, names and of the
    candidates, with `run`, which runs `fdl lock` or `fdl pin`. A candidate that others cannot
    read as FDL v2 is left out. The file is as it was afterwards."""
    source = path.read_bytes()
    package = json.loads(source)
    given = package.get(dependency_key(package, lock)) or {}
    candidates = {name: url for name, url in candidates.items() if name not in given}

    def tried(upstreams):
        if not upstreams and not given and not package.get(DEFINITIONS):
            return
        path.write_text(json.dumps(named(package, upstreams, lock)))
        run()

    def readable(name):
        try:
            tried({name: candidates[name]})
        except subprocess.CalledProcessError:
            print(f"::warning::{candidates[name]} cannot be read as FDL v2: the version will not name it as an upstream")
            return False
        return True

    try:
        try:
            tried(candidates)
        except subprocess.CalledProcessError:
            if not candidates:
                raise
            tried({name: url for name, url in candidates.items() if readable(name)})
    finally:
        path.write_bytes(source)


def pinned(root):
    """Alias -> URL of what `pin` noted in the dataset directory `root`."""
    path = Path(root) / LOCK
    if path.is_file():
        noted = json.loads(path.read_bytes()).get("dependencies") or {}
        return {name: entry["url"] for name, entry in noted.items()}
    path = Path(root) / ".fdl/upstreams.json"
    noted = json.loads(path.read_bytes()) if path.is_file() else {}
    return {name: entry["url"] for name, entry in noted.items() if name != DEFINITIONS}


def add_reads(manifest, upstreams):
    """Add the tables of the upstreams that the compiled SQL of dbt's models reads to what
    the models depend on."""
    import duckdb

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
