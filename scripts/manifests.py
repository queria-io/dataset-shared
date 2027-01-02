"""Read what fdl writes, the version list and the manifest of a commit, and prepare what it reads.

FDL 2.0.0 renames some properties and moves the manifest from `commits/<commit>.json` to
`datapackage-<commit>.json`. Versions published before keep their files, so both are read.
"""

import json
import re

from published_snapshot import published_snapshot

SCHEMA = re.compile(r"(https://fdl\.queria\.io/schemas/)(dataset|schema|table)/v1(\.json)")


def name_schemas(root):
    """Name the JSON Schemas of 2.0.0 in the descriptions in `root`, a copy that fdl commits.
    The repositories name those of the alphas, which 2.0.0 refuses."""
    for path in (root / "datapackage.json", *root.rglob("*.fdl.yml"), *root.rglob("*.fdl.md")):
        text = path.read_text()
        if (new := SCHEMA.sub(r"\1v2/\2\3", text)) != text:
            path.write_text(new)


def version_number(entry):
    """Legacy entries used fdl:version. A new index uses the resource name."""
    return entry["fdl:version"] if "fdl:version" in entry else entry["name"]


def dataset_id(manifest):
    if "id" in manifest:
        if "fdl:id" in manifest and manifest["fdl:id"] != manifest["id"]:
            raise ValueError("Conflicting id and fdl:id in dataset descriptor")
        return manifest["id"]
    return manifest["fdl:id"]


def canonical_id(source):
    """Return a build descriptor without the legacy root alias. Preserve column IDs."""
    if "fdl:id" not in source:
        return source
    package = source | {"id": dataset_id(source)}
    del package["fdl:id"]
    return package


def paths(commit):
    """Where the manifest of a commit can be, from the root of the dataset."""
    return f"datapackage-{commit}.json", f"commits/{commit}.json"


def hidden(resource):
    return bool(resource.get("queria:hidden", resource.get("fdl:hidden", resource.get("hidden"))))


def is_table(resource):
    """A local commit of FDL 2.0.0 can lack `fdl:files`, so that does not tell a table."""
    return resource.get("type") == "table" or "fdl:files" in resource


def has_files(resource, folder, read_parent, base):
    """Find data files in a legacy manifest, the local catalog or a restored parent."""
    if "fdl:files" in resource:
        return bool(resource["fdl:files"])
    name = resource["name"]
    if not re.fullmatch(r"[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*", name):
        raise ValueError(f"Invalid table name: {name}")
    if read_parent and not (folder / "catalog").exists():
        # Nothing to commit. The verified parent has its original descriptor alone.
        _, snapshot = published_snapshot(folder.name, name, base, read_parent)
    else:
        metadata = folder / "catalog" / name / "metadata/v1.metadata.json"
        snapshot = json.loads(metadata.read_bytes())["snapshots"][0]
    return str(snapshot["summary"]["total-data-files"]) != "0"


def unread(manifest, folder, read_parent=None, base=None):
    """The tables that `fdl commit` could not read. It only warns of them. An empty
    `fdl:unchecked` says that all the keys were checked."""
    return [
        r["name"]
        for r in manifest["resources"]
        if r.get("fdl:unchecked")
        or (is_table(r) and not hidden(r) and "fdl:profile" not in r and has_files(r, folder, read_parent, base))
    ]


def languages(manifest, entry):
    """The languages in which `entry`, a table or a column, has a title or a description.
    None is the language of a dataset that names none."""
    texts = [entry[key] for key in ("title", "description") if entry.get(key)]
    main = (manifest.get("languages") or [manifest.get("language")])[0]
    found = {language for text in texts for language in (text if isinstance(text, dict) else [main])}
    translations = entry.get("fdl:translations") or {}
    return found | {k for k, words in translations.items() if words.get("title") or words.get("description")}
