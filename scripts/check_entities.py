"""Fail closed if a commit drops entity definitions, including translated fields.

Compare declarations with a manifest, two successive manifests, or the base and
merge commits of a pull request. The PR check is offline. Before a push,
verify referenced terms against pinned public manifests without credentials.
"""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import urlopen
from uuid import UUID
from pathlib import Path
import subprocess

import rdf_metadata


def definitions(package):
    keys = [key for key in ("queria:entities", "fdl:entities", "entities") if key in package]
    if len(keys) > 1:
        raise ValueError(f"Conflicting definitions: {keys}")
    return package[keys[0]] if keys else []


def present(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(present(item) for item in value)
    if isinstance(value, dict):
        return any(present(item) for item in value.values())
    return value is not None


def fields(package):
    """Both authoring and publication formats, independent of field order."""
    main = (package.get("languages") or [package.get("language") or "und"])[0]
    entities = definitions(package)
    if not isinstance(entities, list):
        raise ValueError("Expected an array of entities")
    found = set()
    for entity in entities:
        name = entity["name"]
        if (name, "name") in found:
            raise ValueError(f"Duplicate entity {name}")
        found.add((name, "name"))
        for key in ("title", "description", "synonyms"):
            value = entity.get("fdl:" + key, entity.get(key))
            texts = value if isinstance(value, dict) else {main: value}
            for language, text in texts.items():
                if present(text):
                    found.add((name, f"{key}.{language}"))
            for language, translated in entity.get("fdl:translations", {}).items():
                if present(translated.get("fdl:" + key, translated.get(key))):
                    found.add((name, f"{key}.{language}"))
        for key, published in (("pattern", "pattern"), ("register", "fdl:register"),
                               ("former_names", "fdl:formerNames")):
            if present(entity.get(published, entity.get(key))):
                found.add((name, key))
    for name in rdf_metadata.validate(package):
        found.add((name, "name"))
        found.add((name, "register"))
    return found


def identifiers(package):
    """Compare the actual assignments on columns, even if the dictionary survives."""
    return {
        (table["name"], column["name"]): name
        for table in package.get("resources", [])
        for column in (table.get("schema") or {}).get("fields", [])
        if (name := rdf_metadata.term(column))
    }


def with_definitions(root, package):
    """Run on staged sources only. Leave explicit providers and local definitions alone."""
    import fdl_files

    if package.get("name") == "vocabulary" or package.get("fdl:definitions") or "dependencies" in package:
        return package
    local = defined_names(package)
    for _, table in fdl_files.files(root):
        for field in table.get("columns") or []:
            if (name := rdf_metadata.term(field)) and not urlsplit(name).scheme and name not in local:
                return package | {"fdl:definitions": {"vocabulary": {
                    "url": "https://data.queria.io/datasets/queria/vocabulary/",
                    "version": "=1.2.0",
                }}}
    return package


def defined_names(package):
    """A register lists values and by itself does not define the identifier."""
    result = set()
    for term in definitions(package) or []:
        if ("fdl:register" in term or "register" in term) and not term.keys() - {"name", "register", "fdl:register"}:
            continue
        for name in {term["name"], *term.get("fdl:formerNames", term.get("former_names", []))}:
            if name in result:
                raise ValueError(f"Duplicate entity {name}")
            result.add(name)
    return result


def pinned_manifest(entry):
    """Read only the pinned descriptor, never the current version or its data files."""
    import manifests

    if not entry.get("hash"):
        raise ValueError(f"Missing dependency hash for {entry['name']}")
    url = entry["url"]
    parts = urlsplit(url)
    commit = entry["commit"]
    if (parts.scheme not in ("file", "https", "http") or parts.username is not None
            or parts.query or parts.fragment or str(UUID(commit)) != commit.lower()):
        raise ValueError("Invalid dependency location or commit")
    for path in manifests.paths(commit):
        try:
            with urlopen(url.rstrip("/") + "/" + path, timeout=30) as response:
                raw = response.read()
        except HTTPError as error:
            if error.code == 404:
                continue
            raise
        except URLError as error:
            if isinstance(error.reason, FileNotFoundError):
                continue
            raise
        if "sha256:" + hashlib.sha256(raw).hexdigest() != entry.get("hash"):
            raise ValueError(f"Dependency hash mismatch for {entry['name']}")
        descriptor = json.loads(raw)
        if manifests.dataset_id(descriptor) != entry["id"] or descriptor.get("fdl:commit") != commit:
            raise ValueError(f"Dependency identity mismatch for {entry['name']}")
        return descriptor
    raise RuntimeError(f"Missing dependency manifest for {entry['name']}")


def check_resolved(manifest):
    """Use the definitions of direct inputs for unresolved columns, with local precedence."""
    needed = {name for name in identifiers(manifest).values() if not urlsplit(name).scheme} - defined_names(manifest)
    if not needed:
        return
    # Older CLIs already resolved these from the versioned provider.
    imported = {name for source in (manifest.get("fdl:definitions") or []) for name in source["entities"]}
    providers = {}
    # Distinct aliases can refer to the same pinned descriptor. Reuse only
    # within this check, keeping the hash and the exact commit as the key.
    pins = {}
    for dep in manifest.get("dependencies", []):
        pins.setdefault((dep["id"], dep["commit"], dep.get("hash")), dep)
    if pins:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for dep, descriptor in zip(pins.values(), pool.map(pinned_manifest, pins.values())):
                for name in sorted(needed & defined_names(descriptor)):
                    if name in providers:
                        raise RuntimeError(f"Conflicting entity {name} in {providers[name]} and {dep['name']}")
                    providers[name] = dep["name"]
    unknown = needed - imported - providers.keys()
    if unknown:
        raise RuntimeError("Unresolved column identifiers: " + ", ".join(sorted(unknown)))


def previous_fields(package):
    # Some old published manifests explicitly serialize the absent array as null.
    # This exception does not apply to a new commit or a source declaration.
    if package.get("fdl:commit") and "entities" in package and package["entities"] is None:
        package = {**package, "entities": []}
    return fields(package)


def check(candidate, *required):
    actual = fields(candidate)
    missing = set().union(*(previous_fields(source) for source in required if source)) - actual
    if missing:
        grouped = defaultdict(list)
        for name, key in sorted(missing):
            grouped[name].append(key)
        details = [name + ": " + ", ".join(keys) for name, keys in grouped.items()]
        raise RuntimeError(f"Missing definitions for {len(grouped)} entities:\n" + "\n".join(details))

    # Local code-to-label tables have no vocabulary name to track in fields().
    def local_registers(package):
        for table in package.get("resources", []):
            ref = table.get("queria:register")
            if ref and "label" in ref:
                yield table["name"], ref["column"], ref["label"]

    expected = {r for source in required if source for r in local_registers(source)}
    if removed := expected.difference(local_registers(candidate)):
        raise RuntimeError(f"Missing table registers: {sorted(removed)}")

    assigned = identifiers(candidate)
    lost = sorted({
        f"{table}.{column} ({name})"
        for source in required if source
        for (table, column), name in identifiers(source).items()
        if assigned.get((table, column)) != name
    })
    if lost:
        raise RuntimeError("Missing column identifiers: " + ", ".join(lost))


def at(ref, path):
    # A deleted declaration is meaningful. An unavailable base must fail CI.
    if not subprocess.check_output(["git", "ls-tree", ref, "--", path]):
        return {}
    package = json.loads(subprocess.check_output(["git", "show", f"{ref}:{path}"]))
    # PRs can move a root register into the table declaration. Read both revisions
    # from Git instead of comparing the working copy to itself.
    folder = Path(path).parent
    match = subprocess.run(
        ["git", "grep", "-l", "-z", "-F", "queria:register", ref, "--",
         str(folder / "*.fdl.yml"), str(folder / "*.fdl.md")],
        capture_output=True, text=True,
    )
    if match.returncode == 1:
        return package
    match.check_returncode()
    import fdl_files

    for filename in filter(None, match.stdout.split("\0")):
        text = subprocess.check_output(["git", "show", filename], text=True)
        table = fdl_files.parse_text(Path(filename), text)
        if "queria:register" in table:
            package.setdefault("resources", []).append({
                "name": table["table"], "queria:register": table["queria:register"],
                "schema": {"fields": table.get("columns", [])},
            })
    return package


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args()
    for path in args.paths:
        check(at("HEAD", path), at(args.base, path))
