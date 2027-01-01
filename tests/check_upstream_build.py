"""Run staging's upstream replay against an empty Actions-local store."""

import json
import os
from pathlib import Path
import sys
import tempfile
import time

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import staging_full as full
import staging_inputs as stage
import staging_upstream as upstream


def verify(root):
    source = json.loads((root / "datapackage.json").read_bytes())
    key = source["name"]
    name = f"{key}_inputs_{os.environ['GITHUB_RUN_ID']}_1"
    identity = full.prepare(root, source, name)
    upstream.prepare(root, key, name)
    stage.commit(root)
    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / "store"
        store.mkdir()
        parent = None
        for phase in ("initial", "unchanged", "changed"):
            start = time.monotonic()
            pin = upstream.AFTER if phase == "changed" else upstream.BEFORE
            inputs = stage.preflight(root, store, phase, pin=pin)
            if inputs:
                full.build(Path(os.environ["FDL_V2"]), root, store, name, inputs=inputs)
                parent, files = full.snapshot(store, key, name, identity, parent)
                counts = {t: duckdb.read_parquet(paths).count("*").fetchall()[0][0]
                          for t, paths in files.items()}
                if not all(counts.values()):
                    raise RuntimeError("Empty staging table")
                print(parent, counts, flush=True)
            print(f"{phase}: {time.monotonic()-start:.3f}s", flush=True)


if __name__ == "__main__":
    verify(Path(sys.argv[1]).resolve())
