"""Check datapackage.json, *.fdl.yml and *.fdl.md against the JSON Schemas of FDL v2.

check.yml runs it on a pull request of a dataset that has no tabledoc.yml. `fdl check` needs
the tables, which a pull request does not have. So whether the described tables and columns
exist is seen in the Apply, before anything is published.

The schemas are those of the fdl that sync.yml downloads by default.

Usage: python check_fdl.py [directory]
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import fdl_files
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

SYNC = Path(__file__).resolve().parents[1] / ".github/workflows/sync.yml"
KINDS = ("dataset", "schema", "table")
SCHEMAS = "https://raw.githubusercontent.com/queria-io/fdl/{tag}/crates/fdl/schemas/{path}"


def tag() -> str:
    found = re.search(r"FDL_VERSION: \$\{\{ vars\.FDL_V2_VERSION \|\| '([^']+)' \}\}", SYNC.read_text(encoding="utf-8"))
    if not found:
        raise ValueError(f"{SYNC} downloads no fdl")
    return "cli-v" + found[1]


def download(kind: str) -> dict:
    def get(path: str) -> dict:
        with urlopen(SCHEMAS.format(tag=tag(), path=path), timeout=60) as answer:
            return json.load(answer)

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
    # The schemas refer to one another by $id, which is not served.
    registry = Registry().with_resources((s["$id"], Resource.from_contents(s)) for s in schemas.values())
    validators = {kind: Draft202012Validator(schema, registry=registry) for kind, schema in schemas.items()}
    return [
        f"{path}: {'/'.join(map(str, error.absolute_path)) or 'the file'}: {error.message[:300]}"
        for path, kind, found in documents
        for error in validators[kind].iter_errors(found)
    ]


def main(argv: list[str]) -> int:
    found = problems(Path(argv[0] if argv else "."), download)
    for line in found:
        print(f"::error::{line}")
    print(f"fdl files: {len(found)} problem(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
