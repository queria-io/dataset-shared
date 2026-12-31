"""Read a published Iceberg snapshot at a fixed commit."""

import json
import re
from uuid import UUID


def published_snapshot(commit, name, base, read):
    """Return the metadata and current snapshot of this commit's static REST table."""
    if "." not in name:
        name = "main." + name
    if not re.fullmatch(r"[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*", name):
        raise ValueError(f"Invalid table name: {name}")
    namespace, table = name.split(".")
    key = f"rest/{UUID(commit)}/v1/namespaces/{namespace}/tables/{table}"
    raw = read(key)
    if raw is None:
        raise ValueError(f"Missing parent table: {key}")
    response = json.loads(raw)
    metadata = response["metadata"]
    location = f"{base}catalog/{UUID(commit)}/{name}"
    if (metadata.get("location") != location
            or response.get("metadata-location") != location + "/metadata/v1.metadata.json"):
        raise ValueError(f"Unexpected Iceberg location for {name}")
    current = metadata["current-snapshot-id"]
    snapshots = [s for s in metadata["snapshots"] if s["snapshot-id"] == current]
    if len(snapshots) != 1:
        raise ValueError(f"Missing or ambiguous current snapshot for {name}")
    return metadata, snapshots[0]
