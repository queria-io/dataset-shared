"""Bind a Sync directory to its own registered dataset and released writer."""
import json
import os
import re
import sys
from pathlib import Path
from uuid import UUID

import fdl_versions
import manifests


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate migration key: {key}")
        result[key] = value
    return result


def bindings(root):
    path = root / ".github/fdl-migrations.json"
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Expected a repository-local migration file")
    entries = json.loads(path.read_bytes(), object_pairs_hook=unique)
    if not isinstance(entries, dict) or not entries:
        raise ValueError("Expected directory to registered ID mapping")
    seen = set()
    for directory, uid in entries.items():
        if directory != "." and not all(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", part)
                                        for part in directory.split("/")):
            raise ValueError(f"Invalid migration directory: {directory}")
        if not isinstance(uid, str) or str(UUID(uid)) != uid or uid in seen:
            raise ValueError(f"Duplicate or invalid FDL ID in {directory}")
        seen.add(uid)
    return entries


def select(root, directory, entries):
    target = directory.absolute()
    if target.resolve() != target:
        raise ValueError("Expected a real dataset directory")
    key = target.relative_to(root).as_posix()
    uid = entries.get(key)
    package = target / "datapackage.json"
    if uid:
        if (target / "tabledoc.yml").exists() or not package.is_file() or package.is_symlink():
            raise ValueError(f"Expected a native dataset in {key}")
        if manifests.dataset_id(json.loads(package.read_bytes(), object_pairs_hook=unique)) != uid:
            raise ValueError(f"Registered ID mismatch in {key}")
    elif package.is_file():
        source = json.loads(package.read_bytes())
        if any(source.get(k) in entries.values() for k in ("id", "fdl:id")):
            raise ValueError(f"Migrated dataset moved to {key}")
    return uid


def plan(root, directories, policy):
    entries = bindings(root)
    selected = [select(root, d, entries) for d in directories]
    if not any(selected):
        return {}
    version = policy.get("migration")
    if version not in policy["python_wheels"] or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Register a released migration wheel and checksum in the shared policy first")
    return {"version": version, "sha256": policy["python_wheels"][version]}


def main():
    root = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    if os.getenv("FDL_MIGRATED_ID") or os.getenv("FDL_MIGRATION_SHA256"):
        raise ValueError("Cannot combine a migration map with a single ID or index digest")
    if sys.argv[1:] == ["select"]:
        print(select(root, Path.cwd(), bindings(root)) or "")
        return
    dirs = [Path(d) for d in os.getenv("DIRECTORIES", "").split()] or [Path.cwd()]
    result = plan(root, dirs, fdl_versions.load())
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        for key, value in result.items():
            print(f"{key}={value}", file=stream)


if __name__ == "__main__":
    main()
