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

from manifests import version_number

BASE = "https://data.queria.io/datasets/queria/"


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
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,99}", alias) or spec != f"queria/{alias}@*":
            raise ValueError("fast inputs require public queria/NAME@* with the same alias")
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


def choose(name, raw, pin=None):
    package = json.loads(raw)
    if package["name"] != name:
        raise ValueError("wrong package")
    active = {}
    if len({"fdl:version" in item for item in package["resources"]}) > 1:
        raise ValueError("mixed dependency index formats")
    for item in package["resources"]:
        if item.get("fdl:withdrawn") or item.get("fdl:expired"):
            continue
        version = version_number(item)
        if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version):
            raise ValueError("unsupported dependency version")
        if pin and pin != item["fdl:commit"]:
            continue
        key = tuple(map(int, version.split(".")))
        if key in active:
            raise ValueError("duplicate version")
        active[key] = item
    item = active[max(active)]
    commit = str(UUID(item["fdl:commit"]))
    allowed = {f"datapackage-{commit}.json"}
    if "fdl:version" in item:
        allowed.add(f"commits/{commit}.json")
    if (commit != item["fdl:commit"] or item["path"] not in allowed
            or not re.fullmatch("sha256:[0-9a-f]{64}", item["hash"])):
        raise ValueError("invalid dependency entry")
    return dict(version=version_number(item), commit=commit, hash=item["hash"], path=item["path"])


def resolve(deadline):
    def one(name):
        raw = fetch(name, "datapackage.json", deadline, 2**20)
        if raw is None:
            # Only Overture Maps still lacks a public version index.
            from declared_inputs import upstream_commit
            return {"commit": upstream_commit("queria/" + name, deadline)}
        pin = os.getenv("FDL_STAGE_E_STAT") if name == "e_stat" and os.getenv("FDL_V2_STORE") else None
        return choose(name, raw, pin)

    deps = declarations()
    with ThreadPoolExecutor(4) as pool:
        return dict(zip(deps, pool.map(one, deps)))


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def folder():
    return Path(".fdl/input-catalogs").resolve()


def prepare():
    deps = declarations()
    if not deps:
        return
    selected = resolve(time.monotonic() + 30)
    expected = os.getenv("FDL_SELECTED_INPUTS")
    if expected and json.loads(expected) != selected:
        raise ValueError("dependencies changed since preflight; rerun before building")
    folder().mkdir(parents=True)
    (folder() / "selection.json").write_text(json.dumps(selected))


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


def check_lock(source):
    selected = json.loads((folder() / "selection.json").read_bytes())
    lock = json.loads((source / "fdl-lock.json").read_bytes())["dependencies"]
    for name, item in selected.items():
        if "version" in item:
            entry = lock[name]
            if (entry["url"] != BASE + name + "/" or any(entry[k] != item[k]
                    for k in ("version", "commit", "hash"))):
                raise ValueError(f"lock mismatch for {name}")
    return selected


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
            manifest = fetch(name, item["path"], deadline, 32 << 20)
            doc = json.loads(manifest)
            if digest(manifest) != item["hash"] or doc["name"] != name or doc["fdl:commit"] != commit:
                raise ValueError("manifest mismatch")
            # A writer recovery record is outside the manifest hash. Never use it as a public input.
            if "fdl:ducklakeCatalog" not in doc:
                raise ValueError(f"{name}@{commit} requires a pinned Iceberg input, not a DuckLake catalog")
            catalog = doc["fdl:ducklakeCatalog"]
            path = catalog["path"]
            if not re.fullmatch(r"commits/[a-f0-9-]{36}\.db", path):
                raise ValueError("invalid catalog path")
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


if __name__ == "__main__":
    import sys
    if sys.argv[1] == "prepare":
        prepare()
    else:
        materialize()
