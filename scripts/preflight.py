"""Check deterministic inputs before installing Python packages on a clean Actions runner."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
from urllib.request import urlopen

import dbt_select as dbt
import declared_inputs
import publish_v2

# Only reviewed input generators. A new main.py must run normally until its
# external inputs have been reviewed again (git blob IDs, not commit IDs).
GENERATORS = {
    ("queria-io/dataset-calendar", "calendar"): "50362aaa2d7b714064a99945099d4c66dfa82105",
    ("queria-io/ontology", "vocabulary"): "1e11f14172c481f644d28708b21578b04202b279",
}
HOLIDAYS = "https://www8.cao.go.jp/chosei/shukujitsu/syukujitsu.csv"


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def fingerprint(repo, name, wheel):
    if Path("fdl-lock.json").exists():
        return None
    expected = GENERATORS.get((repo, name))
    if not expected or not wheel or git("hash-object", "main.py") != expected:
        return None
    # Include the repository root (Ontology YAML and CSV live above dataset/).
    # Capture the checkout before uv lock changes the working copy.
    if git("status", "--porcelain", "--untracked-files=no"):
        return None
    paths = dbt.build_files() | {p for p in Path("shared/macros").rglob("*") if p.is_file()}
    files = {str(p): dbt.digest(p) for p in sorted(paths)}
    data = [repo, name, git("rev-parse", "HEAD^{tree}"), wheel, files]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def holidays():
    # Match the UTF-8 bytes written by Calendar's prepare_inputs on Linux.
    with urlopen(HOLIDAYS, timeout=15) as response:
        return hashlib.sha256(response.read().decode("cp932").encode()).hexdigest()


def remote_commit(name):
    if os.getenv("FDL_V2_STORE"):
        return dbt.latest_commit()
    # Use the runner's AWS CLI to read the same private objects as the build.
    # Pass ephemeral credentials via the child environment, never argv or logs.
    auth = publish_v2.credentials("queria/" + name)
    return storage_commit(name, auth)


def storage_commit(name, auth):
    env = dict(PATH=os.environ["PATH"], AWS_ACCESS_KEY_ID=auth["access_key_id"],
               AWS_SECRET_ACCESS_KEY=auth["secret_access_key"], AWS_SESSION_TOKEN=auth["session_token"],
               AWS_DEFAULT_REGION=auth["region"], AWS_MAX_ATTEMPTS="1",
               AWS_RESPONSE_CHECKSUM_VALIDATION="when_required")

    def read(key):
        return subprocess.check_output(
            ["aws", "s3", "cp", "--only-show-errors", "--endpoint-url", auth["endpoint"],
             auth["store"] + key, "-"], env=env, stderr=subprocess.DEVNULL, timeout=12)

    return dbt.verified_commit(name, read)


def matches(name, key, latest):
    path = dbt.cache_file()
    if not key or not path.is_file():
        return False
    state = json.loads(path.read_bytes())
    if state.get("preflight") != key or not state.get("commit") or not state.get("release"):
        return False
    if name == "calendar":
        source = state["models"]["models/main/raw/raw_holidays.sql"][1]
        if not source or source != holidays():
            return False
    return latest(name) == state["commit"]


def main(*, latest=None):
    # An explicit migration always needs a complete local snapshot.
    if "FDL_MIGRATE_ID" in os.environ or "FDL_MIGRATE_SHA256" in os.environ:
        return
    name = json.loads(Path("datapackage.json").read_bytes())["name"]
    if declared_inputs.CONFIG.is_file():
        selected = {}
        inputs = declared_inputs.external_digest(selected)
        key = declared_inputs.fingerprint(os.environ["GITHUB_REPOSITORY"], name,
                                          os.environ["FDL_SHA256"], inputs)
        with open(os.environ["GITHUB_OUTPUT"], "a") as outputs:
            print("input_key=" + key, file=outputs)
            if selected:
                print("selected=" + json.dumps(selected, sort_keys=True), file=outputs)
            print("external=" + inputs, file=outputs)
            if declared_inputs.matches(key, name, latest or remote_commit):
                print("Declared inputs and published commit match. Skipping setup and build.")
                print("skip=true", file=outputs)
        return
    key = fingerprint(os.environ["GITHUB_REPOSITORY"], name, os.environ["FDL_SHA256"])
    if not key:
        return
    with open(os.environ["GITHUB_OUTPUT"], "a") as outputs:
        print("fingerprint=" + key, file=outputs, flush=True)
        if matches(name, key, remote_commit):
            print("Inputs and published commit match. Skipping setup and build.")
            print("skip=true", file=outputs)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # A miss, corrupt cache or unavailable storage never authorizes a skip.
        print(f"Preflight unavailable ({type(error).__name__}). Running the normal build.")
