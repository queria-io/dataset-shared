"""Opt-in selection for deterministic, file-backed dbt projects with a restored FDL catalog."""

import hashlib
import json
import os
from pathlib import Path

PENDING = Path(".fdl/dbt-inputs.json")
PARENT = Path(".fdl/parent.json")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot(inputs):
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


def selection(inputs):
    if not os.getenv("FDL_DBT_STATE_DIR") or os.getenv("FDL_NATIVE_BUILD") != "1":
        return None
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
    save()
