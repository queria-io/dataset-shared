"""Plan descriptor upgrades from public release metadata with GET requests only."""

import argparse
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID

import manifests
from published_snapshot import published_snapshot

ROOT = "https://data.queria.io/datasets/queria/"
NAME = re.compile(r"[a-z0-9_-]+")
SCHEMA = "https://fdl.queria.io/schemas/v2/manifest.json"
OLD = "https://fdl.queria.io/profiles/2/datapackage.json"


def read(url):
    with urlopen(Request(url, headers={"User-Agent": "dataset-shared-plan-v2"}), timeout=45) as response:
        return response.read()


def has_delete_sources(table, commit, root, read_object):
    if "fdl:files" in table:
        return any(f.get("deletes") for f in table["fdl:files"])

    metadata, snapshot = published_snapshot(commit, table["name"], root, read_object)
    summary = snapshot["summary"]
    # FDL omits both totals on tables without deletes. A missing source for
    # an active delete must not be reported as a clean table.
    files = int(summary.get("total-delete-files", "0"))
    rows = int(summary.get("total-position-deletes", "0"))
    sources = sum(k.startswith("fdl.delete-source.") for k in metadata.get("properties", {}))
    if files != sources or rows < 0 or bool(rows) != bool(files):
        raise ValueError(f"Inconsistent delete metadata for {table['name']}")
    return files > 0


def inspect(name, get):
    """Only use validated object keys on the chosen host. Never follow dependency URLs."""
    if not NAME.fullmatch(name):
        raise ValueError("invalid dataset name")
    root = ROOT + name + "/"
    index = json.loads(get(root + "datapackage.json"))

    def number(entry):
        value = entry["fdl:version"]
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
            raise ValueError("unsupported version")
        return tuple(map(int, value.split(".")))

    active = [e for e in index["resources"] if "fdl:expired" not in e and "fdl:withdrawn" not in e]
    if not active:
        raise ValueError("no active version")
    entry = max(active, key=number)
    commit = str(UUID(entry["fdl:commit"]))
    modern, legacy = manifests.paths(commit)
    if entry["path"] not in (modern, legacy):
        raise ValueError("unknown manifest path")
    raw = get(root + entry["path"])
    if entry["hash"] != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise ValueError("manifest hash mismatch")
    doc = json.loads(raw)
    if doc["name"] != name or doc["fdl:commit"] != commit or "fdl:withdrawn" in doc or "fdl:expired" in doc:
        raise ValueError("unexpected manifest")
    if doc["$schema"] not in (OLD, SCHEMA):
        raise ValueError("unknown manifest schema")
    if index.get("id") and index["id"] != manifests.dataset_id(doc):
        raise ValueError("dataset id mismatch")

    upstreams = set()
    external = set()
    for key in ("fdl:upstreams", "fdl:dependencies", "fdl:definitions"):
        for pin in doc.get(key, []):
            url = pin["url"].removesuffix("/")
            peer = url.removeprefix(ROOT)
            if url.startswith(ROOT) and NAME.fullmatch(peer):
                upstreams.add(peer)
            else:
                external.add(pin["name"])
    tables = [r for r in doc["resources"] if r.get("type") == "table"]
    return {
        "version": entry["fdl:version"],
        "commit": commit,
        "path": entry["path"],
        "schema": doc["$schema"],
        "upgrade": entry["path"] != modern or doc["$schema"] != SCHEMA,
        "tables": len(tables),
        "tables_with_delete_sources": sum(
            has_delete_sources(r, commit, root, lambda key: get(root + key)) for r in tables
        ),
        "saved_catalog": bool(doc.get("fdl:ducklakeCatalog")),
        "upstreams": sorted(upstreams),
        "external": sorted(external),
    }


def check(name):
    try:
        return inspect(name, read)
    except HTTPError as e:
        return {"error": f"HTTP {e.code}"}
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as e:
        return {"error": str(e) if type(e) is ValueError else type(e).__name__}


def plan(records):
    """Order the versioned packages only. Unresolved inputs keep their dependents on hold."""
    pending = {k for k, v in records.items() if v.get("upgrade")}
    available = {k for k, v in records.items() if v.get("upgrade") is False}
    batches = []
    while pending:
        batch = sorted(
            k for k in pending
            if not records[k]["external"] and set(records[k]["upstreams"]) <= available
        )
        if not batch:
            break
        batches.append(batch)
        available.update(batch)
        pending.difference_update(batch)
    blocked = {
        k: sorted(set(records[k]["upstreams"]) - available)
        + ["external:" + a for a in records[k]["external"]]
        for k in sorted(pending)
    }
    return {"batches": batches, "blocked": blocked, "datasets": records}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="+")
    names = sorted(set(parser.parse_args().names))
    with ThreadPoolExecutor(max_workers=4) as pool:
        records = dict(zip(names, pool.map(check, names)))
    report = plan(records)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 2 if report["blocked"] or any("error" in r for r in records.values()) else int(bool(report["batches"]))


if __name__ == "__main__":
    raise SystemExit(main())
