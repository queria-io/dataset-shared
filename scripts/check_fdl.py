"""Check datapackage.json, *.fdl.yml and *.fdl.md against the JSON Schemas of FDL v2.

check.yml runs it on a pull request of a dataset that has no tabledoc.yml. `fdl check` needs
the tables, which a pull request does not have. So whether the described tables and columns
exist is seen in the Apply, before anything is published.

Check both the active release and the migration candidate, once per distinct tag.

Usage: python check_fdl.py [directory]
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import fdl_files
import fdl_versions
import manifests
import project_settings
import rdf_metadata
import upstreams
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

KINDS = ("dataset", "schema", "table")
SCHEMAS = "https://raw.githubusercontent.com/queria-io/fdl/{tag}/{root}/fdl/schemas/{path}"


def tag() -> str:
    return "cli-v" + fdl_versions.version_for(os.getenv("GITHUB_REPOSITORY", ""))


def download(kind: str, release: str | None = None) -> dict:
    selected = release or tag()
    wheel = selected.removeprefix("cli-v") in fdl_versions.load().get("python_wheels", {})
    root = "src" if wheel else "crates"

    def get(path: str) -> dict:
        with urlopen(SCHEMAS.format(tag=selected, root=root, path=path), timeout=60) as answer:
            return json.load(answer)

    if wheel:
        return get(f"v2/{kind}.json")
    try:
        # The alpha versions of fdl check these, and also hold those of v2/ before they use them.
        return get(f"{kind}/v1.json")
    except HTTPError as error:
        if error.code != 404:
            raise
        return get(f"v2/{kind}.json")


def problems(root: Path, schema_of) -> list[str]:
    documents = [
        ("datapackage.json", "dataset", fdl_files.package(root)),
        *((path, "schema" if "schema" in found else "table", found) for path, found in fdl_files.files(root)),
    ]
    schemas = {kind: schema_of(kind) for kind in KINDS}
    # New CLIs receive a normalized temporary descriptor, even for repositories
    # that still use legacy declarations. Never write into the checkout.
    if "dependencies" in schemas["dataset"].get("properties", {}):
        path, kind, source = documents[0]
        if isinstance(source, dict):
            try:
                if "fdl:dbt" in source:
                    project_settings.dbt_input(source)
                package = upstreams.combined_dependencies(project_settings.descriptor(source))
                if "rdfType" in schemas["table"].get("$defs", {}).get("column", {}).get("properties", {}):
                    columns = schemas["table"]["$defs"]["column"]["properties"]
                    package = rdf_metadata.convert(package, [d for _, k, d in documents if k == "table"],
                                                   detached="dimension" not in columns)
                for _, category, record in documents[1:]:
                    if "hidden" not in schemas[category].get("properties", {}):
                        rdf_metadata.move_hidden(record)
                documents[0] = path, kind, package
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                return [f"{path}: invalid legacy declaration: {error}"]
    # Match the conversion on the copy committed by build_v2.py.
    for _, kind, document in documents:
        if isinstance(document, dict) and "/schemas/v2/" in schemas[kind]["$id"]:
            if isinstance(document.get("$schema"), str):
                document["$schema"] = manifests.SCHEMA.sub(r"\1v2/\2\3", document["$schema"])
    # The 0.55 schema predates dependencies. Validate only the pinned subset
    # consumed by the build, leaving all other keys to the original schema.
    path, kind, source = documents[0]
    if isinstance(source, dict) and "dependencies" in source and (root / "scripts/inputs.json").is_file():
        import pinned_inputs
        try:
            pinned_inputs.declarations(root)
        except (ValueError, AttributeError) as error:
            return [f"{path}: invalid pinned dependencies: {error}"]
        if "dependencies" not in schemas["dataset"].get("properties", {}):
            documents[0] = path, kind, {k: v for k, v in source.items() if k != "dependencies"}
    # The schemas refer to one another by $id, which is not served.
    registry = Registry().with_resources((s["$id"], Resource.from_contents(s)) for s in schemas.values())
    validators = {kind: Draft202012Validator(schema, registry=registry) for kind, schema in schemas.items()}
    return [
        f"{path}: {'/'.join(map(str, error.absolute_path)) or 'the file'}: {error.message[:300]}"
        for path, kind, found in documents
        for error in validators[kind].iter_errors(found)
    ]


def main(argv: list[str]) -> int:
    root = Path(argv[0] if argv else ".")
    found = []
    for release in dict.fromkeys([tag(), "cli-v" + fdl_versions.load()["candidate"]]):
        errors = problems(root, lambda kind: download(kind, release))
        found.extend(f"{release}: {error}" for error in errors)
    for line in found:
        print(f"::error::{line}")
    print(f"fdl files: {len(found)} problem(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
