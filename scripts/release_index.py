"""Read immutable legacy entries followed by a new series in the same FDL index."""

from datetime import datetime
import re
from uuid import UUID


def version_number(entry):
    version = entry.get("fdl:version", entry.get("name"))
    if not isinstance(version, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version):
        raise ValueError("Unsupported version")
    if "name" in entry and entry["name"] != version:
        raise ValueError("Conflicting name and fdl:version")
    return version


def number(entry):
    parts = tuple(map(int, version_number(entry).split(".")))
    if max(parts) >= 2**53:
        raise ValueError("Unsupported version number")
    return parts


def inactive(entry):
    return any(key in entry for key in ("fdl:withdrawn", "fdl:expired", "fdl:expiring"))


def check_status(entry):
    for key in ("fdl:expired", "fdl:published"):
        if key not in entry:
            continue
        value = entry[key]
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
            raise ValueError(f"Invalid {key} timestamp")
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    if "fdl:withdrawn" in entry:
        if "fdl:expired" in entry:
            raise ValueError("A release cannot be both withdrawn and expired")
        reason = entry["fdl:withdrawn"]
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Invalid withdrawal")
    if "fdl:expiring" in entry and entry["fdl:expiring"] is not True:
        raise ValueError("Invalid expiration marker")


def validate_history(listing):
    """Check the transition before filtering expired entries or selecting a pin.

    A new series starts at the major after the highest legacy release, including
    expired versions. Do not sort or rewrite the historical prefix.
    """
    rows = listing.get("resources")
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Expected version resources")
    versions = set()
    commits = set()
    mixed = any("fdl:version" in row for row in rows) and any("fdl:version" not in row for row in rows)
    identity = listing.get("id")
    if mixed and (
        listing.get("profile") != "data-package-catalog"
        or listing.get("$schema") != "https://fdl.queria.io/schemas/v2/catalog.json"
        or not isinstance(listing.get("name"), str) or not listing["name"]
        or not isinstance(identity, str) or str(UUID(identity)) != identity
    ):
        raise ValueError("Invalid mixed version index identity or schema")
    highest_old = previous = None
    for row in rows:
        check_status(row)
        current = number(row)
        if current in versions:
            raise ValueError("Duplicate version")
        versions.add(current)
        legacy = "fdl:version" in row
        if legacy:
            if mixed and "fdl:expiring" in row:
                raise ValueError("Cannot migrate while a legacy version is expiring")
            if previous is not None:
                raise ValueError("Invalid mixed index: legacy version after the new series")
            highest_old = max(highest_old or current, current)
        else:
            if "fdl:withdrawn" in row or "fdl:expiring" in row:
                raise ValueError("Legacy status on a new version")
            if mixed:
                if highest_old is None:
                    raise ValueError("Invalid mixed index: new version before legacy history")
                if previous is None and current != (highest_old[0] + 1, 0, 0):
                    raise ValueError("Invalid first version after the legacy history")
                if previous is not None and current <= previous:
                    raise ValueError("New versions must increase")
            previous = current
        if mixed:
            commit = row.get("fdl:commit")
            if not isinstance(commit, str) or str(UUID(commit)) != commit or UUID(commit).version != 7:
                raise ValueError("Invalid commit ID")
            if commit in commits:
                raise ValueError("Duplicate commit")
            commits.add(commit)
            if "fdl:catalog" in row and (not legacy or row["fdl:catalog"] != f"catalog/{commit}/"):
                raise ValueError("Invalid fdl:catalog")
            if row.get("path") != f"datapackage-{commit}.json" and not (
                legacy and row.get("path") == f"commits/{commit}.json"
            ):
                raise ValueError("Unexpected commit path")
            if not ("fdl:expired" in row or "fdl:withdrawn" in row) or "hash" in row:
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(row.get("hash"))):
                    raise ValueError("Invalid version hash")
    return mixed
