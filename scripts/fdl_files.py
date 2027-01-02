"""Read the description files of FDL v2: datapackage.json, *.fdl.yml and *.fdl.md."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import yaml

#: Folders that hold no description files of the dataset.
SKIPPED = {"shared", "target", "dbt_packages", "node_modules", "tables"}


class Loader(yaml.SafeLoader):
    """Keep the same scalar and duplicate-key rules when rewriting FDL headers."""

    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep=deep)
        if len(result) != len(node.value) or not all(isinstance(k, str) for k in result):
            raise ValueError(f"Duplicate or non-string key at {node.start_mark}")
        return result


Loader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag not in {"tag:yaml.org,2002:timestamp", "tag:yaml.org,2002:bool"}]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}

Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(true|True|TRUE|false|False|FALSE)$"), list("tTfF"))

def parse(path: Path) -> dict:
    """What the file describes, without the guide that follows the front matter of a *.fdl.md."""
    return parse_text(path, path.read_text(encoding="utf-8"))


def parse_text(path: Path, text: str) -> dict:
    if path.suffix == ".md":
        _, front, _ = text.split("---\n", 2)
        text = front
    return yaml.load(text, Loader) or {}


def package(root: Path) -> dict:
    return json.loads((root / "datapackage.json").read_text(encoding="utf-8"))


def _skipped(part: str) -> bool:
    return part in SKIPPED or part.startswith(".")


def files(root: Path) -> Iterator[tuple[str, dict]]:
    """The path and content of each file that describes a schema or a table."""
    found = [p.relative_to(root) for pattern in ("*.fdl.yml", "*.fdl.md") for p in root.rglob(pattern)]
    for path in sorted(p for p in found if not any(_skipped(part) for part in p.parts)):
        if any((root / p / "datapackage.json").is_file() for p in path.parents if p.parts):
            continue
        yield path.as_posix(), parse(root / path)
