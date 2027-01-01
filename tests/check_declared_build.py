"""Check a real public checkout with the staging build helpers and no remote writes."""
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import staging_full
import staging_inputs


def verify(root):
    name = json.loads((root / "datapackage.json").read_bytes())["name"]
    with tempfile.TemporaryDirectory() as folder:
        store = Path(folder) / "store"
        store.mkdir()
        inputs = staging_inputs.preflight(root, store, "initial")
        staging_full.build(Path(os.environ["FDL_V2"]), root, store, name, inputs=inputs)
        staging_inputs.preflight(root, store, "unchanged")
        sql = next((root / "models").rglob("*.sql"))
        with sql.open("a") as out:
            out.write("\n-- staging replay\n")
        staging_inputs.commit(root)
        changed = staging_inputs.preflight(root, store, "changed")
        if changed["FDL_INPUT_KEY"] == inputs["FDL_INPUT_KEY"]:
            raise RuntimeError("SQL change missed")
        print("Verified initial build, no input body on replay, rebuild requested after SQL change")


if __name__ == "__main__":
    verify(Path(sys.argv[1]).resolve())
