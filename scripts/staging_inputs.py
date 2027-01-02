"""Exercise the production preflight against a private staging publication."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from uuid import UUID

import dbt_select
from preflight import storage_commit as aws_commit
from r2_preflight import curl_commit as storage_commit, measure
import publish_v2
import staging_full as full
import staging_upstream as upstream
from staging_check import api, checked_dataset, exchange, require, store_for

TARGET = {**upstream.TARGETS, "calendar": "calendar.day", "vocabulary": "terms.data_elements",
          "zipcode": "addresses.postal_codes", "imi": "vocabulary.terms",
          "lg_code": "main.mart_lg_code", "jla": "ndc9.relations"}


def change(root, package):
    if package in ("calendar", "vocabulary"):
        full.change(root, package)
    else:
        model = {
            "zipcode": "addresses/mart/mart_postal_codes.sql",
            "imi": "vocabulary/mart/terms.sql",
            "lg_code": "main/mart/mart_lg_code.sql",
            "jla": "ndc9/mart/ndc9_relations.sql",
        }[package]
        path = root / "models" / model
        sql = path.read_text().strip().removesuffix(";")
        if package == "lg_code":
            # Drop a ward so the remaining wards still have their parent cities.
            sql += "\norder by (code_type = 'ward') desc, lg_code"
        path.write_text(sql + "\noffset 1\n")


def commit(root):
    # Only tracked edits in the disposable Actions checkout. Never push.
    subprocess.run(["git", "-c", "user.name=Staging", "-c", "user.email=staging@example.org",
                    "commit", "-qam", "Staging fixture"], cwd=root, check=True,
                   env={"PATH": os.environ["PATH"]})


def preflight(root, store, phase, *, pin=None):
    out = store.parent / "outputs"
    out.write_text("")
    state = str(store.parent / "inputs")
    env = dict(PATH=os.environ["PATH"], GITHUB_REPOSITORY=os.environ["GITHUB_REPOSITORY"],
               FDL_SHA256=os.environ["FDL_SHA256"], FDL_V2_STORE=str(store),
               FDL_INPUT_STATE=state, GITHUB_OUTPUT=str(out))
    if pin:
        env["FDL_STAGE_E_STAT"] = pin
    result = subprocess.run([sys.executable, "shared/scripts/preflight.py"], cwd=root,
                            env=env, text=True, stdout=subprocess.PIPE, check=True)
    print(result.stdout, flush=True)
    values = dict(line.split("=", 1) for line in out.read_text().splitlines())
    require(values.get("input_key") and values.get("external"), "Preflight unavailable")
    skip = values.get("skip") == "true"
    require(skip == (phase == "unchanged"), "Unexpected preflight decision")
    if skip:
        urls = json.loads((root / "scripts/inputs.json").read_bytes())["https"]
        require("HTTP 200" not in result.stdout and result.stdout.count("no body).") == len(urls),
                "Expected no input body transfer")
        return None
    inputs = dict(FDL_INPUT_KEY=values["input_key"], FDL_INPUT_EXTERNAL=values["external"],
                  FDL_INPUT_STATE=state)
    if values.get("selected"):
        inputs["FDL_SELECTED_INPUTS"] = values["selected"]
    if pin:
        # A new upstream release may leave every selected indicator unchanged.
        # Exercise staging publication even in that case.
        inputs.update(FDL_STAGE_E_STAT=pin, FDL_ALLOW_EMPTY="1")
    return inputs


def cache_dir():
    return Path(os.environ["RUNNER_TEMP"]) / "staging-inputs"


def seed(state, name, version):
    info = json.loads((state / "declared-v1.json").read_bytes())
    require(info["name"] == name and info["commit"] == version, "Wrong cached publication")
    cache = cache_dir()
    cache.mkdir()
    for path in state.iterdir():
        require(not path.is_symlink() and path.is_file() and
                re.fullmatch(r"(declared-v1|validator-[a-f0-9]{64})\.json", path.name),
                "Unexpected input state")
        shutil.copyfile(path, cache / path.name)
    print(f"Saved hashes for {name} at {version}", flush=True)


def replay(root, source):
    run_id = os.environ["STG_INPUT_CACHE_RUN"]
    require(re.fullmatch("[0-9]+", run_id) and run_id != os.environ["GITHUB_RUN_ID"],
            "Expected a different staging run")
    cache = cache_dir()
    info = json.loads((cache / "declared-v1.json").read_bytes())
    name = info["name"]
    require(re.fullmatch(source["name"] + "_inputs_" + run_id + "_[0-9]+", name),
            "Cache does not belong to this dataset and run")
    version = str(UUID(info["commit"]))
    mode = os.environ.get("STG_PROFILE", "parallel")
    require(mode in ("serial", "aws", "parallel", "prefetch"), "Unknown staging profile")
    print("Replay mode:", mode, flush=True)
    with measure("checkout"):
        full.prepare(root, source, name)
        commit(root)

    def dataset():
        token = exchange("token")["token"]
        with measure("dataset"):
            row = api("/datasets/queria/" + name, token=token)[1]["dataset"]
            dataset_id = checked_dataset(row, name)
            require(row["catalog_etag"] == version, "Published version changed")
            return dataset_id

    def objects(dataset_id, auth):
        store_for(auth, dataset_id)
        with measure("storage"):
            if mode == "prefetch":
                actual = storage_commit(name, auth, version)
            else:
                verify = storage_commit if mode == "parallel" else aws_commit
                actual = verify(name, auth)
            require(actual == version, "Staging R2 version changed")

    def local():
        with measure("inputs"):
            check_inputs(root, version, cache)

    if mode == "serial":
        objects(dataset(), exchange("r2-credentials", dataset="queria/" + name))
        local()
    else:
        # Both exchanges use distinct OIDC audiences. Do not read objects until
        # the service account, private dataset identity and store agree.
        with ThreadPoolExecutor(max_workers=3) as pool:
            inputs = pool.submit(local)
            identity = pool.submit(dataset)
            credentials = pool.submit(exchange, "r2-credentials", dataset="queria/" + name)
            objects(identity.result(), credentials.result())
            inputs.result()
    print(f"Verified staging replay: {name} at {version}; no setup, build or publish", flush=True)
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print("skip=true", file=out)


def check_inputs(root, version, cache):
    with tempfile.TemporaryDirectory() as temp:
        out = Path(temp) / "outputs"
        env = dict(PATH=os.environ["PATH"], GITHUB_REPOSITORY=os.environ["GITHUB_REPOSITORY"],
                   FDL_SHA256=os.environ["FDL_SHA256"], FDL_INPUT_STATE=str(cache),
                   GITHUB_OUTPUT=str(out))
        result = subprocess.run([sys.executable, "-S", "shared/scripts/staging_inputs.py", version],
                                env=env, cwd=root, text=True, capture_output=True,
                                check=True)
        print(result.stdout, flush=True)
        require(out.is_file() and "skip=true" in out.read_text().splitlines(),
                "Restored inputs did not match")


def run(binary, root, source):
    import duckdb

    package = source["name"]
    run_id, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    require(package in TARGET and run_id.isdecimal() and attempt.isdecimal(), "Invalid staging target")
    name = f"{package}_inputs_{run_id}_{attempt}"
    path = "/datasets/queria/" + name
    identity = full.prepare(root, source, name)
    replay_upstream = package in upstream.TARGETS
    if replay_upstream:
        upstream.prepare(root, package, name)
    commit(root)
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp).resolve()
        store = base / "store"
        store.mkdir()
        parent = previous = count = None
        for phase in ("initial", "unchanged", "changed"):
            print(f"Checking {name} {phase}", flush=True)
            pin = None
            if replay_upstream:
                pin = upstream.catalog(root, phase)
            elif phase == "changed":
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
            inputs = preflight(root, store, phase, pin=pin)
            if inputs is None:
                print("Verified unchanged: 0 input bytes, no setup, build, upload or publish", flush=True)
                continue
            full.build(binary, root, store, name, inputs=inputs)
            version, files = full.snapshot(store, package, name, identity, parent)
            actual = duckdb.read_parquet(files[TARGET[package]]).count("*").fetchall()[0][0]
            require(actual > 0 and (replay_upstream or count is None or actual == count - 1), "Unexpected changed row count")
            # Long builds can outlive the token used for preflight.
            if package in ("area_stats", "gov_documents"):
                token = exchange("token")["token"]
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
            if phase == "initial" and os.getenv("STG_INPUT_CACHE_RUN") == "seed":
                seed(base / "inputs", name, version)
                return
            parent, previous, count = version, restored, actual


if __name__ == "__main__":
    # No Access or OIDC credentials are passed to the subprocess doing Git and input checks.
    import preflight as probe
    probe.main(latest=lambda _: str(UUID(sys.argv[1])))
