"""Verify published metadata before setup. Never include arguments in logs."""
import hashlib
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

import dbt_select
import declared_inputs
import manifests
import preflight
import publish_v2


@contextmanager
def measure(label):
    start = time.perf_counter()
    try:
        yield
    finally:
        print(f"replay_ms {label} {(time.perf_counter() - start) * 1000:.1f}", flush=True)


def signed_read(auth, key):
    """Read only the metadata for a dataset-scoped R2 session."""
    if not (re.fullmatch(r"https://[a-f0-9]{32}\.r2\.cloudflarestorage\.com", auth["endpoint"])
            and re.fullmatch(r"s3://queria(?:-stg)?/(?:[a-zA-Z0-9_-]+/)+", auth["store"])):
        raise ValueError("Unexpected R2 store")
    if not re.fullmatch(r"datapackage\.json|commits/HEAD|(?:datapackage-|commits/)[a-f0-9-]{36}\.json", key):
        raise ValueError("Unexpected metadata key")
    # Send temporary credentials on stdin, not argv, environment or disk.
    user = auth["access_key_id"] + ":" + auth["secret_access_key"]
    token = "x-amz-security-token: " + auth["session_token"]
    if any(not 33 <= ord(c) <= 126 for c in user + auth["session_token"]):
        raise ValueError("Invalid credential characters")
    config = f"user = {json.dumps(user)}\nheader = {json.dumps(token)}\n"
    url = auth["endpoint"] + "/" + auth["store"].removeprefix("s3://") + key
    response = subprocess.check_output(
        ["curl", "-q", "--silent", "--fail", "--proto", "=https", "--max-time", "12",
         "--aws-sigv4", "aws:amz:auto:s3", "--config", "-", "--header",
         "x-amz-content-sha256: " + hashlib.sha256(b"").hexdigest(),
         "--write-out", "%{http_code}", "--", url],
        input=config.encode(), env={"PATH": os.environ["PATH"]}, timeout=13,
        stderr=subprocess.DEVNULL)
    if not response.endswith(b"200"):
        raise ValueError("Unexpected R2 response")
    return response[:-3]


def curl_commit(name, auth, cached=None, layout=None):
    def read(key):
        label = {"datapackage.json": "index", "commits/HEAD": "head"}.get(key, "manifest")
        with measure("r2_" + label):
            return signed_read(auth, key)

    if cached is None:
        return dbt_select.verified_commit(name, read)
    return parallel_commit(name, read, cached, layout)


def parallel_commit(name, read, cached, layout=None):
    """Predict a single manifest. Only the verified live index can select it."""
    version = str(UUID(cached))
    current, legacy = manifests.paths(version)
    # A new production cache has no path hint. Read the index and HEAD together,
    # then follow the index once. Later checks can start all three reads at once.
    predicted = current
    if layout is not None:
        hint = layout.read_bytes() if layout.is_file() else b""
        predicted = {b"legacy": legacy, b"current": current}.get(hint)
    selected = None
    with ThreadPoolExecutor(max_workers=3) as pool:
        paths = ("datapackage.json", predicted, "commits/HEAD")
        tasks = {key: pool.submit(read, key) for key in paths if key}

        def resolve(key):
            nonlocal selected
            if key in (current, legacy):
                selected = key
                if key != predicted:
                    # A legacy publication may use another path for the same ID.
                    return read(key)
            if key not in tasks:
                raise ValueError("Published version differs from cache")
            return tasks[key].result()

        actual = dbt_select.verified_commit(name, resolve)
    if actual != version:
        return None
    if layout is not None:
        layout.write_bytes(b"legacy" if selected == legacy else b"current")
    return actual


def production_commit(name, cached, layout):
    with measure("credentials"):
        auth = publish_v2.credentials("queria/" + name)
    if not auth["store"].startswith("s3://queria/"):
        raise ValueError("Unexpected production bucket")
    with measure("storage"):
        return curl_commit(name, auth, cached, layout)


def main(*, parallel=True):
    # The build fingerprint still covers the original preflight and build scripts.
    # A miss must emit input_key/external for the next successful publication.
    if os.getenv("FDL_V2_STORE") or not declared_inputs.CONFIG.is_file():
        return preflight.main()
    state = declared_inputs.state_path()
    try:
        info = json.loads(state.read_bytes())
        name = json.loads(Path("datapackage.json").read_bytes())["name"]
        if info["name"] != name or not info["fingerprint"]:
            raise ValueError("Wrong cache")
        cached = str(UUID(info["commit"]))
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return preflight.main(latest=lambda _: None)
    with ThreadPoolExecutor(max_workers=1) as pool:
        remote = pool.submit(production_commit, name, cached if parallel else None, state.with_name("r2-layout"))
        preflight.main(latest=lambda dataset: remote.result() if dataset == name else None)


if __name__ == "__main__":
    try:
        with measure("total"):
            main()
    except Exception as error:
        print(f"Preflight unavailable ({type(error).__name__}). Running the normal build.")
