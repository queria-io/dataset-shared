"""Resolve a published FDL dataset to its versioned DuckLake catalog for a build."""
import hashlib
import json
import re
from urllib.request import Request, urlopen
from uuid import UUID

if __package__:
    from .release_index import inactive, number, validate_history
else:
    from release_index import inactive, number, validate_history


def catalogs(name, *, token=None, read=None):
    """Yield pinned catalog and data URLs in descending release order."""
    if not re.fullmatch(r"[a-z0-9_]+", name):
        raise ValueError("Invalid dataset name")
    base = f"https://data.queria.io/datasets/queria/{name}/"

    def download(path):
        request = Request(base + path, headers={"User-Agent": "queria-build/catalog"})
        if token and (value := token()):
            request.add_unredirected_header("Authorization", "Bearer " + value)
        with urlopen(request, timeout=60) as response:
            return response.read()

    read = read or download
    listing = json.loads(read("datapackage.json"))
    if listing["name"] != name:
        raise ValueError("Unexpected dataset")

    validate_history(listing)

    entries = sorted(listing["resources"], key=number, reverse=True)
    for entry in entries:
        if inactive(entry):
            continue
        commit = str(UUID(entry["fdl:commit"]))
        if entry["path"] not in (f"commits/{commit}.json", f"datapackage-{commit}.json"):
            raise ValueError("Unexpected manifest path")
        raw = read(entry["path"])
        if "sha256:" + hashlib.sha256(raw).hexdigest() != entry["hash"]:
            raise ValueError("Manifest checksum mismatch")
        manifest = json.loads(raw)
        if manifest["name"] != name or manifest["fdl:commit"] != commit:
            raise ValueError("Unexpected published version")
        if listing.get("id") and manifest.get("id", manifest.get("fdl:id")) != listing["id"]:
            raise ValueError("Dataset ID mismatch")
        if "fdl:version" not in entry or "fdl:ducklakeCatalog" not in manifest:
            raise ValueError(f"{name}@{commit} requires a pinned Iceberg input")
        catalog = manifest["fdl:ducklakeCatalog"]
        if catalog["path"] != f"commits/{commit}.db" or catalog["dataPath"] != base + "tables/":
            raise ValueError("Unexpected catalog location")
        yield base + catalog["path"], catalog["dataPath"]
