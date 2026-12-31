"""Fail closed if a commit drops entity definitions, including translated fields.

Compare declarations with a manifest, two successive manifests, or the base and
merge commits of a pull request. No network access or dataset credentials.
"""
import argparse
from collections import defaultdict
import json
import subprocess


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
    entities = package.get("fdl:entities", package.get("entities", []))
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
    return found


def identifiers(package):
    """Compare the actual assignments on columns, even if the dictionary survives."""
    return {
        (table["name"], column["name"]): column.get("fdl:entity", column.get("entity"))
        for table in package.get("resources", [])
        for column in (table.get("schema") or {}).get("fields", [])
        if column.get("fdl:entity") or column.get("entity")
    }


def with_definitions(root, package):
    """Run on staged sources only. Leave explicit providers and local definitions alone."""
    import fdl_files

    if package.get("name") == "vocabulary" or package.get("fdl:definitions"):
        return package
    local = {e["name"] for e in package.get("entities") or []}
    for _, table in fdl_files.files(root):
        for field in table.get("columns") or []:
            if field.get("entity") and field["entity"] not in local:
                return package | {"fdl:definitions": {"vocabulary": {
                    "url": "https://data.queria.io/datasets/queria/vocabulary/",
                    "version": "=1.2.0",
                }}}
    return package


def check_resolved(manifest):
    """The CLI accepts unknown entities. Verify the definitions actually recorded."""
    local = {name for name, key in fields(manifest) if key == "name"}
    imported = {name for source in manifest.get("fdl:definitions", []) for name in source["entities"]}
    unknown = set(identifiers(manifest).values()) - local - imported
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

    assigned = identifiers(candidate)
    lost = sorted({
        f"{table}.{column} ({name})"
        for source in required if source
        for (table, column), name in identifiers(source).items()
        if (table, column) not in assigned
    })
    if lost:
        raise RuntimeError("Missing column identifiers: " + ", ".join(lost))


def at(ref, path):
    # A deleted declaration is meaningful. An unavailable base must fail CI.
    if not subprocess.check_output(["git", "ls-tree", ref, "--", path]):
        return {}
    return json.loads(subprocess.check_output(["git", "show", f"{ref}:{path}"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args()
    for path in args.paths:
        check(at("HEAD", path), at(args.base, path))
