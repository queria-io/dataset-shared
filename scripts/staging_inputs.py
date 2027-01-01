"""Exercise the production preflight against a private staging publication."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import duckdb
import dbt_select
import publish_v2
import staging_full as full
from staging_check import api, checked_dataset, exchange, require, store_for

TARGET = {"calendar": "calendar.day", "vocabulary": "terms.data_elements",
          "zipcode": "addresses.postal_codes", "imi": "vocabulary.terms"}


def change(root, package):
    if package in ("calendar", "vocabulary"):
        full.change(root, package)
    else:
        path = root / ("models/addresses/mart/mart_postal_codes.sql" if package == "zipcode"
                       else "models/vocabulary/mart/terms.sql")
        path.write_text(path.read_text().strip().removesuffix(";") + "\noffset 1\n")


def commit(root):
    # Only tracked edits in the disposable Actions checkout. Never push.
    subprocess.run(["git", "-c", "user.name=Staging", "-c", "user.email=staging@example.org",
                    "commit", "-qam", "Staging fixture"], cwd=root, check=True,
                   env={"PATH": os.environ["PATH"]})


def preflight(root, store, phase):
    out = store.parent / "outputs"
    out.write_text("")
    state = str(store.parent / "inputs")
    env = dict(PATH=os.environ["PATH"], GITHUB_REPOSITORY=os.environ["GITHUB_REPOSITORY"],
               FDL_SHA256=os.environ["FDL_SHA256"], FDL_V2_STORE=str(store),
               FDL_INPUT_STATE=state, GITHUB_OUTPUT=str(out))
    result = subprocess.run([sys.executable, "shared/scripts/preflight.py"], cwd=root,
                            env=env, text=True, stdout=subprocess.PIPE, check=True)
    print(result.stdout, flush=True)
    values = dict(line.split("=", 1) for line in out.read_text().splitlines())
    require(values.get("input_key") and values.get("external"), "Preflight unavailable")
    skip = values.get("skip") == "true"
    require(skip == (phase == "unchanged"), "Unexpected preflight decision")
    if skip:
        urls = json.loads((root / "scripts/inputs.json").read_bytes())["https"]
        require("HTTP 200" not in result.stdout and result.stdout.count("HTTP 304") == len(urls),
                "Expected no input body transfer")
        return None
    return dict(FDL_INPUT_KEY=values["input_key"], FDL_INPUT_EXTERNAL=values["external"],
                FDL_INPUT_STATE=state)


def run(binary, root, source):
    package = source["name"]
    run_id, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    require(package in TARGET and run_id.isdecimal() and attempt.isdecimal(), "Invalid staging target")
    name = f"{package}_inputs_{run_id}_{attempt}"
    path = "/datasets/queria/" + name
    identity = full.prepare(root, source, name)
    commit(root)
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp).resolve()
        store = base / "store"
        store.mkdir()
        parent = previous = count = None
        for phase in ("initial", "unchanged", "changed"):
            print(f"Checking {name} {phase}", flush=True)
            if phase == "changed":
                change(root, package)
                commit(root)
            token = exchange("token")["token"]
            if parent:
                row = api(path, token=token)[1]["dataset"]
                require(checked_dataset(row, name) == dataset_id and row["catalog_etag"] == parent,
                        "Unexpected staging version")
                auth = exchange("r2-credentials", dataset="queria/" + name)
                store_for(auth, dataset_id)
                read, *_ = publish_v2.storage(auth)
                require(dbt_select.verified_commit(name, read) == parent, "Unexpected remote HEAD")
            inputs = preflight(root, store, phase)
            if inputs is None:
                print("Verified unchanged: 0 input bytes, no setup, build, upload or publish", flush=True)
                continue
            full.build(binary, root, store, name, inputs=inputs)
            version, files = full.snapshot(store, package, name, identity, parent)
            actual = duckdb.read_parquet(files[TARGET[package]]).count("*").fetchall()[0][0]
            require(actual > 0 and (count is None or actual == count - 1), "Unexpected changed row count")
            if not parent:
                row = api("/datasets", {"name": name, "owner": "queria", "visibility": "private"},
                          token, (201,))[1]["dataset"]
                dataset_id = checked_dataset(row, name)
            row = api(path, token=token)[1]["dataset"]
            require(checked_dataset(row, name) == dataset_id and row["catalog_etag"] == parent,
                    "Staging version moved before upload")
            auth = exchange("r2-credentials", dataset="queria/" + name)
            store_for(auth, dataset_id)
            restored = base / phase
            full.transfer(auth, store, restored, previous)
            require(full.snapshot(restored, package, name, identity, parent)[0] == version,
                    "Wrong uploaded version")
            api(path + "/publish", {"version_id": version}, token, (200, 201))
            row = api(path, token=token)[1]["dataset"]
            require(checked_dataset(row, name) == dataset_id and row["catalog_etag"] == version,
                    "Wrong published version")
            print(f"Published {name} {phase}: {version}, {TARGET[package]} rows={actual}", flush=True)
            parent, previous, count = version, restored, actual
