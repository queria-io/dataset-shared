"""Read what fdl writes, the version list and the manifest of a commit, and prepare what it reads.

FDL 2.0.0 renames some properties and moves the manifest from `commits/<commit>.json` to
`datapackage-<commit>.json`. Versions published before keep their files, so both are read.
"""

import re

SCHEMA = re.compile(r"(https://fdl\.queria\.io/schemas/)(dataset|schema|table)/v1(\.json)")


def name_schemas(root):
    """Name the JSON Schemas of 2.0.0 in the descriptions in `root`, a copy that fdl commits.
    The repositories name those of the alphas, which 2.0.0 refuses."""
    for path in (root / "datapackage.json", *root.rglob("*.fdl.yml"), *root.rglob("*.fdl.md")):
        text = path.read_text()
        if (new := SCHEMA.sub(r"\1v2/\2\3", text)) != text:
            path.write_text(new)


def dataset_id(manifest):
    return manifest.get("id") or manifest["fdl:id"]


def paths(commit):
    """Where the manifest of a commit can be, from the root of the dataset."""
    return f"datapackage-{commit}.json", f"commits/{commit}.json"


def hidden(resource):
    return bool(resource.get("fdl:hidden", resource.get("hidden")))


def unread(manifest):
    """The tables that `fdl commit` could not read. It only warns of them. An empty
    `fdl:unchecked` says that all the keys were checked."""
    return [
        r["name"]
        for r in manifest["resources"]
        if r.get("fdl:unchecked") or (r.get("fdl:files") and not hidden(r) and "fdl:profile" not in r)
    ]


def languages(manifest, entry):
    """The languages in which `entry`, a table or a column, has a title or a description.
    None is the language of a dataset that names none."""
    texts = [entry[key] for key in ("title", "description") if entry.get(key)]
    main = (manifest.get("languages") or [manifest.get("language")])[0]
    found = {language for text in texts for language in (text if isinstance(text, dict) else [main])}
    translations = entry.get("fdl:translations") or {}
    return found | {k for k, words in translations.items() if words.get("title") or words.get("description")}
