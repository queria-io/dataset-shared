"""List physical Parquet files, leaving row selection to the Iceberg SQL reader."""

import hashlib
from io import BytesIO
from uuid import UUID

from fastavro import reader

from published_snapshot import published_snapshot


def qualified(name):
    return name if "." in name else "main." + name


def data_files(resource, commit, base, read):
    if "fdl:files" in resource:
        return resource["fdl:files"]
    return iceberg_files(qualified(resource["name"]), commit, base, read, allow_deletes=True)


def iceberg_files(table, commit, base, read, *, allow_deletes):
    """Readers of raw Parquet must reject snapshots that need delete processing."""
    metadata, snapshot = published_snapshot(commit, table, base, read)
    summary = snapshot["summary"]
    if not allow_deletes and any(int(summary.get(key, 0)) for key in (
        "total-delete-files", "total-position-deletes", "total-equality-deletes",
    )):
        raise ValueError(f"Unexpected deletes for {table}")
    prefix = f"catalog/{UUID(commit)}/{table}/metadata/"

    def relative(url, required):
        # The catalog can only name objects under this publication. Never fetch
        # absolute URLs, follow another host or mix commits during comparison.
        if not url.startswith(base + required):
            raise ValueError(f"Unexpected Iceberg location for {table}")
        path = url[len(base):]
        if any(c in path for c in ("?", "#", "%", "\\")) or set(path.split("/")) & {"", ".", ".."}:
            raise ValueError(f"Invalid file path for {table}")
        return path

    def avro(url):
        path = relative(url, prefix)
        raw = read(path)
        if raw is None:
            raise ValueError(f"Missing manifest: {path}")
        return reader(BytesIO(raw))

    files = {}
    for manifest in avro(snapshot["manifest-list"]):
        if manifest["content"] == 1:  # Delete manifests, including Puffin deletion vectors.
            if not allow_deletes:
                raise ValueError(f"Unexpected deletes for {table}")
            continue
        if manifest["content"] != 0:
            raise ValueError(f"Invalid manifest content for {table}")
        for entry in avro(manifest["manifest_path"]):
            if entry["status"] == 2:
                continue
            data = entry["data_file"]
            path = relative(data["file_path"], "")
            if entry["status"] not in (0, 1) or data["content"] != 0 or path in files:
                raise ValueError(f"Invalid data entry for {table}")
            key = hashlib.sha256(path.encode()).hexdigest()
            files[path] = {
                "path": path, "bytes": data["file_size_in_bytes"], "rows": data["record_count"],
                "hash": metadata.get("properties", {}).get("fdl.sha256." + key),
            }
    if len(files) != int(summary["total-data-files"]) or sum(f["rows"] for f in files.values()) != int(summary["total-records"]):
        raise ValueError(f"Incomplete snapshot for {table}")
    return list(files.values())
