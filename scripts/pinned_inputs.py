"""Resolve public Queria dependencies before setup. No third-party imports."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from uuid import UUID

from manifests import dataset_id, is_table
from release_index import inactive, number, validate_history, version_number

BASE = "https://data.queria.io/datasets/queria/"


EXACT = r"=?(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"


def declarations(root=Path(".")):
    if not (root / "scripts/inputs.json").is_file():
        return {}
    package = json.loads((root / "datapackage.json").read_bytes())
    deps = package.get("dependencies", {})
    if "dependencies" in package and ("fdl:dependencies" in package or not deps):
        raise ValueError("expected a single nonempty dependency map")
    if deps and json.loads((root / "scripts/inputs.json").read_bytes()).get("upstreams"):
        raise ValueError("declare dependencies only once")
    if not isinstance(deps, dict) or len(deps) > 16:
        raise ValueError("expected up to 16 dependencies")
    for alias, spec in deps.items():
        if (not re.fullmatch(r"[a-z_][a-z0-9_]{0,99}", alias) or not isinstance(spec, str)
                or not re.fullmatch(rf"queria/{alias}@(?:\*|{EXACT})", spec)):
            raise ValueError("fast inputs require public queria/NAME@* or an exact version with the same alias")
    return deps


def fetch(name, key, deadline, limit, *, legacy=False):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("dependency timeout")
    raw = subprocess.check_output([
        "curl", "-q", "--silent", "--globoff", "--proto", "=https",
        "--header", "Cache-Control: no-cache", "--max-time", str(seconds),
        "--max-filesize", str(limit), "--write-out", "%{http_code}",
        *(["--include"] if legacy else []), "--", BASE + name + "/" + key,
    ], env={"PATH": os.environ["PATH"]}, timeout=seconds + 1)
    if raw[-3:] == b"404" and name == "overturemaps" and key == "datapackage.json":
        return None
    if raw[-3:] != b"200" or len(raw) > limit + 3:
        raise ValueError(f"cannot read dependency {name} ({raw[-3:]!r})")
    return raw[:-3]


def choose(name, raw, pin=None, *, version=None):
    package = json.loads(raw)
    if package["name"] != name:
        raise ValueError("wrong package")
    active = {}
    validate_history(package)
    for item in package["resources"]:
        if inactive(item):
            continue
        if pin and pin != item["fdl:commit"]:
            continue
        if version and version_number(item) != version:
            continue
        active[number(item)] = item
    if not active:
        raise ValueError(f"no active release matching {name}")
    item = active[max(active)]
    commit = str(UUID(item["fdl:commit"]))
    allowed = {f"datapackage-{commit}.json"}
    if "fdl:version" in item:
        allowed.add(f"commits/{commit}.json")
    if (commit != item["fdl:commit"] or item["path"] not in allowed
            or not re.fullmatch("sha256:[0-9a-f]{64}", item["hash"])):
        raise ValueError("invalid dependency entry")
    selected = dict(version=version_number(item), commit=commit, hash=item["hash"], path=item["path"])
    if "id" in package or "fdl:version" not in item:
        selected["id"] = package["id"]
    if "fdl:version" not in item:
        selected["iceberg"] = True
    return selected


def ducklake_input(name, raw, pin=None):
    item = choose(name, raw, pin)
    if item.get("iceberg"):
        raise ValueError(f"{name}@{item['commit']} requires a pinned Iceberg input")
    return item


def verify_iceberg(name, item, deadline):
    if os.getenv("FDL_ICEBERG_INPUTS") not in ("1", "all"):
        raise ValueError(f"{name}@{item['commit']} requires a pinned Iceberg input")
    # Only a public, fixed REST endpoint. Disallow redirects via Iceberg configuration.
    config = json.loads(fetch(name, f"rest/{item['commit']}/v1/config", deadline, 1 << 20))
    if not isinstance(config, dict) or config.get("defaults", {}) != {} or config.get("overrides", {}) != {}:
        raise ValueError("unexpected Iceberg REST config")


def build_input(name, raw, pin, version=None):
    item = choose(name, raw, pin, version=version)
    if os.getenv("FDL_ICEBERG_INPUTS") == "all" and not item.get("iceberg"):
        # For rehearsals against an old release, require an advertised catalog.
        row = next(row for row in json.loads(raw)["resources"] if row["fdl:commit"] == item["commit"])
        if row.get("fdl:catalog") != f"catalog/{item['commit']}/":
            raise ValueError(f"{name} does not advertise a fixed Iceberg catalog")
        item["iceberg"] = True
    return item


def resolve(deadline):
    def one(name):
        requested = deps[name].split("@")[1].lstrip("=")
        version = None if requested == "*" else requested
        raw = fetch(name, "datapackage.json", deadline, 2**20)
        if raw is None:
            if version or os.getenv("FDL_ICEBERG_INPUTS") == "all":
                raise ValueError("a fixed input requires a public version index")
            # Only Overture Maps still lacks a public version index.
            from declared_inputs import upstream_commit
            return {"commit": upstream_commit("queria/" + name, deadline)}
        pin = os.getenv("FDL_STAGE_E_STAT") if name == "e_stat" and os.getenv("FDL_V2_STORE") else None
        selected = build_input(name, raw, pin, version=version)
        if selected.get("iceberg"):
            verify_iceberg(name, selected, deadline)
        return selected

    deps = declarations()
    with ThreadPoolExecutor(4) as pool:
        selected = dict(zip(deps, pool.map(one, deps)))
    # The build's temporary FDL project must not silently advance a repository pin.
    if Path("fdl-lock.json").is_file():
        bind_lock(Path("fdl-lock.json"), selected, repository=True)
    return selected


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def folder():
    return Path(".fdl/input-catalogs").resolve()


def prepare():
    deps = declarations()
    expected = os.getenv("FDL_SELECTED_INPUTS")
    if not deps:
        if os.getenv("FDL_ICEBERG_INPUTS") == "all":
            raise ValueError("Declare Iceberg inputs in dependencies")
        if expected and json.loads(expected):
            raise ValueError("dependencies removed since preflight")
        from declared_inputs import sources, verify_upstreams
        _, datasets = sources()
        if datasets:
            verify_upstreams(datasets, time.monotonic() + 30)
        return
    selected = resolve(time.monotonic() + 30)
    if expected and json.loads(expected) != selected:
        raise ValueError("dependencies changed since preflight; rerun before building")
    folder().mkdir(parents=True)
    (folder() / "selection.json").write_text(json.dumps(selected))


def guard_repository_lock():
    # copy_sources deliberately excludes the repository lock. With no verified
    # selection the temporary project could silently resolve a newer version.
    path = Path("fdl-lock.json")
    if path.is_file() and not declarations():
        bind_lock(path, {}, repository=True)


def for_build(package):
    if not package.get("dependencies") or not Path("scripts/inputs.json").is_file():
        return package
    selected = json.loads((folder() / "selection.json").read_bytes())
    if selected.keys() != package["dependencies"].keys() or "fdl:dependencies" in package:
        raise ValueError("conflicting dependency selection")
    # Use exact requirements in the temporary CLI project. The repository keeps ranges.
    exact = {k: {"url": BASE + k + "/", "version": "=" + v["version"]}
             for k, v in selected.items() if "version" in v}
    package = package.copy()
    del package["dependencies"]
    return package | {"fdl:dependencies": exact}


def bind_lock(path, selected, *, materialized=False, repository=False):
    document = json.loads(path.read_bytes())
    version = document.get("lockfileVersion", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError("unsupported lock format")
    lock = document.get("dependencies", {})
    if repository and (document.get("definitions") or lock.keys() != {k for k, v in selected.items() if "version" in v}):
        raise ValueError("repository lock requires matching verified inputs")
    for name, item in selected.items():
        if "version" in item:
            entry = lock.get(name, {})
            if (entry.get("url") != BASE + name + "/" or not entry.get("id")
                    or (version == 1 and entry.get("path") != item["path"])
                    or ("catalog" in entry and entry["catalog"] != f"{entry['url']}rest/{item['commit']}")
                    or (version == 2 and ("path" in entry or "catalog" in entry))
                    or any(entry.get(k) != item[k] for k in ("version", "commit", "hash", "id") if k in item)):
                raise ValueError(f"lock mismatch for {name}")
            if item.get("iceberg"):
                expected = {"url": entry["url"], "version": "=" + item["version"]}
                if version != 2 or (not repository and entry.get("requested") != expected):
                    raise ValueError(f"Iceberg lock mismatch for {name}")
            # Earlier indexes omit the dataset ID. Bind the lock to the downloaded descriptor too.
            item["id"] = entry["id"]
            if materialized:
                raw = (folder() / name / "datapackage.json").read_bytes()
                manifest = json.loads(raw)
                if digest(raw) != item["hash"] or dataset_id(manifest) != item["id"]:
                    raise ValueError(f"materialized input mismatch for {name}")
                if item.get("iceberg"):
                    continue
                if digest((folder() / name / "metadata.db").read_bytes()) != manifest["fdl:ducklakeCatalog"]["hash"]:
                    raise ValueError(f"materialized catalog mismatch for {name}")
    return selected


def check_lock(source, *, materialized=False):
    selected = json.loads((folder() / "selection.json").read_bytes())
    bind_lock(source / "fdl-lock.json", selected, materialized=materialized)
    if materialized:
        iceberg = {k: v["commit"] for k, v in selected.items() if v.get("iceberg")}
        if iceberg:
            if (folder() / "dbt/profiles.yml").read_bytes() != dbt_profile(iceberg):
                raise ValueError("Iceberg profile changed during build")
            deadline = time.monotonic() + 30
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(lambda name: verify_current(name, selected[name], deadline), iceberg))
    return selected


def published_sql(sql, selected):
    """Replace dbt's temporary input literals with their verified public manifest URLs."""
    root = folder()
    for name, item in selected.items():
        if "version" not in item:
            continue
        original = str(root / name / "datapackage.json").replace("'", "''")
        if original not in sql:
            continue
        commit = str(UUID(item["commit"]))
        paths = {f"datapackage-{commit}.json", f"commits/{commit}.json"}
        if not re.fullmatch("[a-z0-9_]+", name) or item["path"] not in paths:
            raise ValueError("Invalid pinned manifest path")
        sql = sql.replace("'" + original + "'", "'" + BASE + name + "/" + item["path"] + "'")
    if ".fdl/input-catalogs/" in sql:
        raise ValueError("Unresolved local input path in published SQL")
    return sql


def dbt_profile(iceberg):
    """Change only known public read-only DuckLake inputs in a private copy."""
    import yaml
    from upstreams import ENV_VAR

    def public_root(match):
        if match[2] == "UPSTREAM_CATALOGS" and match[4] in (None, BASE.rstrip("/")):
            return BASE.rstrip("/")
        return match[0]

    profiles = yaml.safe_load(Path("profiles.yml").read_text())
    used = set()
    for profile in profiles.values():
        if not isinstance(profile, dict):
            continue
        for output in (profile.get("outputs") or {}).values():
            seen = set()
            for attachment in output.get("attach") or []:
                name = attachment.get("alias")
                if name not in iceberg:
                    continue
                path = ENV_VAR.sub(public_root, attachment.get("path", ""))
                if (name in seen or output.get("type") != "duckdb" or attachment.get("read_only") is not True
                        or attachment.keys() - {"alias", "path", "is_ducklake", "read_only"}
                        or path != f"ducklake:{BASE}{name}/metadata.db"):
                    raise ValueError(f"expected a single public read-only DuckLake attachment for {name}")
                attachment.clear()
                attachment.update(
                    alias=name, path="x", type="iceberg", read_only=True,
                    options={"URI": f"{BASE}{name}/rest/{iceberg[name]}",
                             "AUTHORIZATION_TYPE": "none", "ACCESS_DELEGATION_MODE": "none"},
                )
                seen.add(name)
                used.add(name)
            if seen:
                extensions = output.setdefault("extensions", [])
                for extension in ("httpfs", "iceberg"):
                    if extension not in extensions:
                        extensions.append(extension)
    if used != iceberg.keys():
        raise ValueError("missing read-only Iceberg input attachment")
    return yaml.safe_dump(profiles, allow_unicode=True, sort_keys=False).encode()


def write_profile(iceberg):
    profile = dbt_profile(iceberg)
    directory = folder() / "dbt"
    directory.mkdir(mode=0o700)
    (directory / "profiles.yml").write_bytes(profile)


def verify_current(name, item, deadline):
    raw = fetch(name, "datapackage.json", deadline, 2**20)
    current = build_input(name, raw, item["commit"]) if raw is not None else {}
    # A legacy header may lack an ID. The checked lock supplies it and
    # materialize checks it against the hash-verified descriptor.
    if "id" not in current and "id" in item:
        current["id"] = item["id"]
    if current != item:
        raise ValueError(f"pinned release changed for {name}")
    verify_iceberg(name, item, deadline)


def materialize():
    selected = check_lock(Path(os.environ["FDL_SOURCE"]))
    deadline = time.monotonic() + 120

    def download(name):
        item = selected[name]
        commit = item["commit"]
        if "version" not in item:
            if name != "overturemaps":
                raise ValueError("unexpected legacy dataset")
            raw = fetch(name, "metadata.db?v=" + commit, deadline, 32 << 20, legacy=True)
            headers, sep, raw = raw.partition(b"\r\n\r\n")
            if not sep or re.findall(rb"(?im)^fdl-version: *([^\r\n]+)", headers) != [commit.encode()]:
                raise ValueError("legacy catalog commit mismatch")
        else:
            if item.get("iceberg"):
                verify_current(name, item, deadline)
            manifest = fetch(name, item["path"], deadline, 32 << 20)
            doc = json.loads(manifest)
            if digest(manifest) != item["hash"] or doc["name"] != name or doc["fdl:commit"] != commit:
                raise ValueError("manifest mismatch")
            # A writer recovery record is outside the manifest hash. Never use it as a public input.
            if dataset_id(doc) != item["id"]:
                raise ValueError("manifest ID mismatch")
            if item.get("iceberg"):
                if not any(is_table(resource) for resource in doc.get("resources", [])):
                    raise ValueError(f"missing Iceberg tables for {name}")
                dest = folder() / name
                dest.mkdir()
                (dest / "datapackage.json").write_bytes(manifest)
                print(f"Verified Iceberg input {name} {commit}", flush=True)
                return
            if "fdl:ducklakeCatalog" not in doc:
                raise ValueError(f"{name}@{commit} requires a pinned Iceberg input, not a DuckLake catalog")
            catalog = doc["fdl:ducklakeCatalog"]
            path = catalog["path"]
            if (not re.fullmatch(r"commits/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\.db", path)
                    or catalog.get("dataPath") != BASE + name + "/tables/"):
                raise ValueError("invalid catalog path")
            if type(catalog.get("bytes")) is not int or not 0 < catalog["bytes"] <= 64 << 20:
                raise ValueError("invalid catalog size")
            raw = fetch(name, path, deadline, 64 << 20)
            if digest(raw) != catalog["hash"] or len(raw) != catalog["bytes"]:
                raise ValueError("catalog mismatch")
        dest = folder() / name
        dest.mkdir()
        if "version" in item:
            (dest / "datapackage.json").write_bytes(manifest)
        (dest / "metadata.db").write_bytes(raw)
        print(f"Verified input {name} {commit} ({len(raw)} bytes)", flush=True)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(download, selected))
    iceberg = {k: v["commit"] for k, v in selected.items() if v.get("iceberg")}
    if iceberg:
        write_profile(iceberg)


if __name__ == "__main__":
    import sys
    if sys.argv[1] == "prepare":
        prepare()
    else:
        materialize()
