"""Opt-in selection for deterministic, file-backed dbt projects with a restored FDL catalog."""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from uuid import UUID

PENDING = Path(os.environ.get("FDL_DBT_PENDING", ".fdl/dbt-inputs.json"))
PARENT = Path(".fdl/parent.json")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot(inputs):
    # Raw file hashes cannot detect changes in attached tables. After a miss
    # (including a failed HEAD), never reuse the file-only model selection.
    declaration = Path("scripts/inputs.json")
    try:
        package = json.loads(Path("datapackage.json").read_bytes())
        if (Path("fdl-lock.json").exists() or package.get("dependencies") or package.get("fdl:dependencies")
                or (declaration.is_file() and "upstreams" in json.loads(declaration.read_bytes()))):
            return None
    except (ValueError, TypeError, OSError):
        return None
    models = sorted(Path("models").rglob("*.sql"))
    names = {path.stem for path in models}
    if len(names) != len(models) or {n for n in names if n.startswith("raw_")} != set(inputs):
        return None
    files = [Path(name) for name in (
        "dbt_project.yml", "profiles.yml", "packages.yml", "package-lock.yml",
        "uv.lock", "pyproject.toml", "main.py", "shared/scripts/dbt_select.py",
    )]
    for root in ("models", "macros", "shared/macros", "seeds", "snapshots"):
        files.extend(p for p in Path(root).rglob("*") if p.is_file() and p not in models)
    return {
        "config": {str(p): digest(p) for p in files if p.is_file()},
        "models": {str(p): [digest(p), digest(inputs[p.stem]) if p.stem in inputs else None]
                   for p in models},
    }


def compare(old, new):
    """None runs all, [] skips materialization, otherwise dbt expands the DAG."""
    if old.get("config") != new["config"] or not isinstance(old.get("models"), dict):
        return None
    if old["models"].keys() != new["models"].keys():
        return None
    return [Path(p).stem + "+" for p, value in new["models"].items() if old["models"][p] != value]


def cache_file():
    name = json.loads(Path("datapackage.json").read_bytes())["name"]
    return Path(os.environ["FDL_DBT_STATE_DIR"]) / (hashlib.sha256(name.encode()).hexdigest() + ".json")


# Files read by the native build, checks and publication. Auth, scheduling,
# staging and unrelated maintenance commands do not define the result.
BUILD_FILES = """
build-fdl.sh build-v2.sh build_v2.py built_from.py check_description.py
check_entities.py check_models.py check_names.py check_shrink.py check_stats.py
dbt_select.py describe_v2.py drop_stale.py fdl_files.py fdl-requirements.txt
manifests.py preflight.py project_settings.py publish_v2.py published_snapshot.py rdf_metadata.py release_index.py upstreams.py
""".split()


def build_files():
    scripts = Path("shared/scripts")
    return {scripts / name for name in BUILD_FILES}


def prepare(inputs):
    state = snapshot(inputs)
    if not state:
        return
    # Cover tracked descriptions, tests and release files, including uncommitted edits.
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "."]).split(b"\0")
    paths = {Path(os.fsdecode(name)) for name in tracked if name}
    paths.update(build_files())
    if key := os.getenv("FDL_DBT_FINGERPRINT"):
        state["preflight"] = key
    paths.add(Path("datapackage.json"))
    state["release"] = {str(p): digest(p) for p in paths if p.is_file()}
    PENDING.write_text(json.dumps(state))


def latest_commit():
    import publish_v2

    name = json.loads(Path("datapackage.json").read_bytes())["name"]
    if folder := os.getenv("FDL_V2_STORE"):
        def read(key):
            path = Path(folder) / key
            return path.read_bytes() if path.is_file() else None
    else:
        found = re.fullmatch(r"https://data\.queria\.io/datasets/([a-z0-9_-]+/[a-z0-9_-]+)/",
                             os.environ["FDL_REMOTE"])
        if not found or found[1].split("/")[1] != name:
            return None
        read, *_ = publish_v2.storage(publish_v2.credentials(found[1]))
    return verified_commit(name, read)


def verified_commit(name, read):
    import publish_v2

    entry = publish_v2.latest_entry(name, read)
    if not entry or "fdl:version" not in entry:
        # New releases do not bind a DuckLake HEAD to the public descriptor.
        return None
    manifest, _ = publish_v2.read_manifest(name, entry, read)
    # A metadata-only release keeps the previous DuckLake catalog. HEAD tracks
    # the catalog writer, while the input cache tracks the published release.
    catalog = manifest.get("fdl:ducklakeCatalog")
    try:
        head = UUID((read("commits/HEAD") or b"").decode().strip())
    except ValueError:
        return None
    if isinstance(catalog, dict) and catalog.get("path") == f"commits/{head}.db":
        return manifest["fdl:commit"]
    return None


def unchanged():
    if os.getenv("FDL_ALLOW_EMPTY") == "1" or os.getenv("FDL_MESSAGE") or os.getenv("FDL_ASSETS"):
        return False
    try:
        state = json.loads(PENDING.read_bytes())
        cached = json.loads(cache_file().read_bytes())
    except (OSError, ValueError):
        return False
    if not isinstance(cached, dict) or not state.get("release"):
        return False
    commit = cached.pop("commit", None)
    return bool(commit and cached == state and latest_commit() == commit)


def selection(inputs):
    if not os.getenv("FDL_DBT_STATE_DIR") or os.getenv("FDL_NATIVE_BUILD") != "1":
        return None
    if os.getenv("FDL_DBT_PREPARED") == "1" and PENDING.exists():
        state = json.loads(PENDING.read_bytes())
    else:
        PENDING.unlink(missing_ok=True)
        state = snapshot(inputs)
    if not state:
        return None
    PENDING.write_text(json.dumps(state))
    if not PARENT.exists() or os.getenv("FDL_ALLOW_EMPTY") == "1":
        return None
    commit = json.loads(PARENT.read_bytes()).get("fdl:commit")
    try:
        old = json.loads(cache_file().read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(old, dict) or not commit or old.get("commit") != commit:
        return None
    return compare(old, state)


def save():
    if not PENDING.exists():
        return
    state = json.loads(PENDING.read_bytes())
    state["commit"] = (Path(os.environ["FDL_SOURCE"]) / ".fdl/HEAD").read_text().strip()
    path = cache_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(path)


if __name__ == "__main__":
    if sys.argv[1:] == ["check"]:
        sys.exit(0 if unchanged() else 1)
    save()
