"""Write the temporary build project for the selected FDL binary."""

import json
import os
import subprocess
from pathlib import Path

import manifests


def supports_config(binary, *command):
    """The feature was introduced without a version bump on the development branch."""
    probe = subprocess.run([binary, "config", *command, "--help"], capture_output=True)
    if probe.returncode not in (0, 2):
        probe.check_returncode()
    return probe.returncode == 0


def dbt_input(source):
    """Use explicit build settings, or the project's earlier dbt declaration."""
    manifest = os.environ.get("FDL_DBT_MANIFEST")
    flags = {"sql": "FDL_DBT_SQL", "import_constraints": "FDL_DBT_IMPORT_CONSTRAINTS"}
    if manifest:
        options = {"manifest": manifest}
        for key, env in flags.items():
            if os.environ.get(env, "0") not in ("0", "1"):
                raise ValueError(f"{env} must be 0 or 1")
            if os.environ.get(env) == "1":
                options[key] = True
    elif any(env in os.environ for env in flags.values()):
        raise ValueError("Specify FDL_DBT_MANIFEST with the dbt options")
    else:
        options = source.get("fdl:dbt")
        if options is None:
            return None
    path = Path(options["manifest"])
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError("dbt manifest must be a relative path within the dataset")
    return options


def descriptor(package):
    """Strip settings managed by the build from the temporary source."""
    package = manifests.canonical_id(package)
    if "fdl:undescribed" in package and package["fdl:undescribed"] != "hidden":
        raise ValueError('fdl:undescribed must be "hidden"')
    return {k: v for k, v in package.items() if k not in ("fdl:publish", "fdl:ducklake", "fdl:dbt", "fdl:undescribed")}


def write(root, binary, package, remote, store, dbt, *, detached=False):
    """Only legacy binaries need build settings embedded in the generated source."""
    hosts = {"remote": {"url": remote, "store": store}}
    lake = {"catalog": "metadata.db", "path": "tables/"}
    given = descriptor(package)
    hide = os.environ.get("FDL_HIDE_UNDESCRIBED", "1" if "fdl:undescribed" in package else "0")
    if hide not in ("0", "1"):
        raise ValueError("FDL_HIDE_UNDESCRIBED must be 0 or 1")
    separate = supports_config(binary)
    # The initial lock command runs before name_schemas updates the copied table descriptions.
    if separate and given.get("$schema") == "https://fdl.queria.io/schemas/dataset/v1.json":
        given["$schema"] = "https://fdl.queria.io/schemas/v2/dataset.json"
    listing = not detached and hide == "1" and separate and supports_config(binary, "listing")
    if hide == "1" and not listing and not detached:
        given["fdl:undescribed"] = "hidden"
    if separate:
        config = {"hosts": hosts, "ducklake": lake}
        if listing:
            config["listing"] = {"hideUndescribed": True}
        if detached and dbt and dbt.get("import_constraints"):
            raise ValueError("Declare constraints explicitly when using detached writer metadata")
        if dbt is not None and not detached:
            config["dbt"] = dbt
        path = root / ".fdl/config.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    else:
        given.update({"fdl:publish": hosts, "fdl:ducklake": lake})
        if dbt is not None:
            given["fdl:dbt"] = dbt
    (root / "datapackage.json").write_text(json.dumps(given, ensure_ascii=False), encoding="utf-8")
    return given
