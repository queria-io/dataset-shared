"""Write dbt's manifest without the models built outside the dataset's own catalog.

A model with `config(database='scratch')` is written to a database that only the build
uses (README.md「層の切り方」), so the published catalog does not hold it.
`tabledoc load` takes every model of the manifest that makes a table for a table of the
dataset, and stops on one the catalog does not hold. build-fdl.sh gives it this manifest.

Usage: python published_manifest.py <target/manifest.json> <catalog name> <output>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def published(manifest: dict, catalog: str) -> dict:
    """``manifest`` without the models whose database is not ``catalog``."""
    return {
        **manifest,
        "nodes": {
            uid: node
            for uid, node in manifest.get("nodes", {}).items()
            if node.get("resource_type") != "model" or (node.get("database") or catalog).lower() == catalog.lower()
        },
    }


if __name__ == "__main__":
    source, catalog, target = sys.argv[1:]
    Path(target).write_text(json.dumps(published(json.loads(Path(source).read_text()), catalog)))
