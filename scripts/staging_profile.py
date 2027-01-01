"""Read-only measurements for the staging replay. Never include arguments in logs."""
import hashlib
import json
import os
import re
import subprocess
import time
from contextlib import contextmanager

import dbt_select


@contextmanager
def measure(label):
    start = time.perf_counter()
    try:
        yield
    finally:
        print(f"replay_ms {label} {(time.perf_counter() - start) * 1000:.1f}", flush=True)


def signed_read(auth, key):
    """Only called after staging_check.store_for validates the bucket and endpoint."""
    if not re.fullmatch(r"datapackage\.json|commits/HEAD|(?:datapackage-|commits/)[a-f0-9-]{36}\.json", key):
        raise ValueError("Unexpected staging object")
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


def curl_commit(name, auth):
    def read(key):
        label = {"datapackage.json": "index", "commits/HEAD": "head"}.get(key, "manifest")
        with measure("r2_" + label):
            return signed_read(auth, key)

    return dbt_select.verified_commit(name, read)
