"""Check a real public checkout with the staging build helpers and no remote writes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import staging_full
import staging_inputs


def verify(source):
    package = json.loads((source / "datapackage.json").read_bytes())
    key = package["name"]
    name = f"{key}_inputs_{os.environ['GITHUB_RUN_ID']}_1"
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder) / "source"
        subprocess.run(["git", "clone", "--quiet", "--no-local", source, root], check=True)
        if key == "deflator":
            # Keep the dbt catalog name. All writes go to an empty local store.
            (root / "shared").symlink_to(Path(__file__).resolve().parents[1])
            declaration = dict(version=1, git=True, https=[], upstreams=["queria/cao", "queria/e_stat"])
            (root / "scripts/inputs.json").write_text(json.dumps(declaration))
            subprocess.run(["git", "add", "scripts/inputs.json"], cwd=root, check=True)
            staging_inputs.commit(root)
            store = Path(folder) / "store"
            store.mkdir()
            inputs = staging_inputs.preflight(root, store, "initial")
            staging_full.build(Path(os.environ["FDL_V2"]), root, store, key, inputs=inputs)
            staging_inputs.preflight(root, store, "unchanged")
            print("Verified public upstream commits and skipped second build")
            return
        identity = staging_full.prepare(root, package, name)
        staging_inputs.commit(root)
        store = Path(folder) / "store"
        store.mkdir()
        parent = count = None
        for phase in ("initial", "unchanged", "changed"):
            if phase == "changed":
                staging_inputs.change(root, key)
                staging_inputs.commit(root)
            inputs = staging_inputs.preflight(root, store, phase)
            if inputs is None:
                print("Verified unchanged: no input body, build skipped")
                continue
            staging_full.build(Path(os.environ["FDL_V2"]), root, store, name, inputs=inputs)
            parent, files = staging_full.snapshot(store, key, name, identity, parent)
            rows = duckdb.read_parquet(files[staging_inputs.TARGET[key]]).count("*").fetchall()[0][0]
            if rows < 1 or (count is not None and rows != count - 1):
                raise RuntimeError("Unexpected changed row count")
            count = rows
            print(f"Verified {phase}: {len(files)} tables, {rows} target rows")


if __name__ == "__main__":
    verify(Path(sys.argv[1]).resolve())
