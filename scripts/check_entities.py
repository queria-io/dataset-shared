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


def check(candidate, *required):
    actual = fields(candidate)
    missing = set().union(*(fields(source) for source in required if source)) - actual
    if missing:
        grouped = defaultdict(list)
        for name, key in sorted(missing):
            grouped[name].append(key)
        details = [name + ": " + ", ".join(keys) for name, keys in grouped.items()]
        raise RuntimeError(f"Missing definitions for {len(grouped)} entities:\n" + "\n".join(details))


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
