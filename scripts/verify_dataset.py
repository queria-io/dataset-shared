"""Exercise a dataset's locked environment without running its downloader or publishing remotely."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

import duckdb
from publish_v2 import latest_entry
from published_files import data_files

SCRIPTS = Path(__file__).resolve().parent
LOAD = """
import importlib.util
import os
import duckdb

if importlib.util.find_spec("fdl") is not None:
    raise RuntimeError("fdl must only be installed in the separate build environment")
with duckdb.connect() as con:
    con.execute(f"ATTACH 'ducklake:sqlite:{os.environ['FDL_WORKING']}' AS lake (DATA_INLINING_ROW_LIMIT 0)")
    con.execute("CREATE TABLE lake.numbers AS SELECT * FROM (VALUES (1, 42.25::DECIMAL(10,2)), (2, NULL)) t(id, amount)")
"""


def verify_refs(manifest):
    """dbt parse only warns about missing models in singular tests."""
    nodes = manifest["nodes"].values()
    names = {node["name"] for node in nodes if node["resource_type"] in ("model", "seed", "snapshot")}
    for node in nodes:
        if node["resource_type"] == "test":
            for ref in node.get("refs", []):
                if not ref.get("package") and ref["name"] not in names:
                    raise ValueError(f"{node['original_file_path']}: unknown ref {ref['name']}")


def verify(dataset, root):
    if not (dataset / "datapackage.json").is_file() or (dataset / "tabledoc.yml").exists():
        raise ValueError("expected a v2-only dataset")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "SSL_CERT_FILE", "UV_CACHE_DIR") if k in os.environ}
    store = root / "store"
    env.update(FDL_V2=str(Path(sys.executable).with_name("fdl")), FDL_AUTHOR="test",
               FDL_REMOTE=store.as_uri() + "/", FDL_V2_STORE=str(store), RUNNER_TEMP=str(root),
               DBT_SEND_ANONYMOUS_USAGE_STATS="false", UV_FROZEN="1")

    def run(*args, cwd=dataset, **extra):
        subprocess.run(args, cwd=cwd, env=env | extra, check=True)

    run("bash", "-n", "scripts/build.sh")
    run(sys.executable, SCRIPTS / "check_models.py", "models")
    run("uv", "run", "dbt", "parse", "--no-partial-parse", FDL_WORKING=str(root / "work.sqlite"),
        FDL_DATA_PATH=str(root / "tables") + "/", DBT_TARGET_PATH=str(root / "parsed"))
    verify_refs(json.loads((root / "parsed/manifest.json").read_bytes()))

    # Use a fresh project so the dataset's declarations, assets and remote inputs
    # cannot be mistaken for the two test rows. Reuse the exact locked Python env.
    fixture = root / "fixture"
    fixture.mkdir()
    for name in ("pyproject.toml", "uv.lock", ".python-version"):
        if (dataset / name).is_file():
            shutil.copyfile(dataset / name, fixture / name)
    # uv resolves editable local sources even when reusing a synced environment.
    import tomllib
    project = tomllib.loads((dataset / "pyproject.toml").read_text())
    for source in project.get("tool", {}).get("uv", {}).get("sources", {}).values():
        if isinstance(source, dict) and source.get("path"):
            local = Path(source["path"])
            if not local.is_absolute() and ".." not in local.parts and local.parts:
                target = fixture / local
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.symlink_to(dataset / local)
    run("git", "init", "-q", cwd=fixture)
    (fixture / ".gitignore").write_text(".venv/\n.fdl/\n")
    (fixture / "models").mkdir()
    (fixture / "datapackage.json").write_text(json.dumps({"name": "demo", "id": "01912345-6789-7890-aaaa-0123456789ab"}))
    (fixture / "numbers.fdl.yml").write_text("table: main.numbers\n")
    (fixture / "load.py").write_text(LOAD)
    run("bash", SCRIPTS / "build-fdl.sh", "python", "load.py", cwd=fixture,
        UV_PROJECT_ENVIRONMENT=str(dataset / ".venv"))

    def read(key):
        return (store / key).read_bytes()

    commit = latest_entry("demo", read)["fdl:commit"]
    files = data_files({"name": "main.numbers"}, commit, env["FDL_REMOTE"], read)
    with duckdb.connect() as db:
        rows = db.read_parquet([str(store / f["path"]) for f in files]).order("id").project("id, amount::varchar").fetchall()
    if rows != [(1, "42.25"), (2, None)]:
        raise ValueError(f"unexpected published rows: {rows}")
    print("Verified local Iceberg snapshot", commit)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        verify(Path.cwd(), Path(directory).resolve())
