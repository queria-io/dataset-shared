# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3==1.45.7", "duckdb==2.0.1", "fastavro==1.12.1", "pyyaml>=6,<7"]
# ///
"""Manual staging-only two-version FDL check. No production or local token fallback."""

import csv
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

import manifests
import publish_v2
from published_files import data_files, qualified
import queria_token

API = "https://stg.queria.io/api"
DATA = "https://data-stg.queria.io/datasets/queria/"
SOURCES = {
    "queria-io/ontology": ("1430566541", "vocabulary", "dataset/datapackage.json"),
    "queria-io/dataset-insee": ("1515965534", "insee", "datapackage.json"),
}
MARKER = "Queria staging check "


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def api(path, body=None, token=None, expected=(200,)):
    headers = {"Content-Type": "application/json"}
    for key in ("ID", "SECRET"):
        value = os.environ.get("STG_ACCESS_CLIENT_" + key)
        require(value, "Missing staging Access client " + key)
        headers["CF-Access-Client-" + key] = value
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(API + path, None if body is None else json.dumps(body).encode(), headers)
    try:
        with build_opener(NoRedirect()).open(request, timeout=120) as response:
            status, result = response.status, json.load(response)
    except HTTPError as error:
        status = error.code
        try:
            result = json.loads(error.read())
        except ValueError:
            result = {}
    print(request.get_method(), path, status, flush=True)
    require(status in expected, f"{path}: HTTP {status} (redirects are disabled)")
    return status, result


def exchange(path, **fields):
    # Audience is the verifier's identifier. Only API above is a request destination.
    audience = publish_v2.EXCHANGE if fields else queria_token.AUDIENCE
    oidc = queria_token._github_oidc_token(audience)
    require(oidc, "GitHub OIDC required")
    result = api("/oidc/github/" + path, {"token": oidc, **fields}, expected=(201,))[1]
    if path == "token":
        require(result.get("principal_type") == "service_account", "Service account required")
        print("Verified service account")
    return result


def checked_dataset(row, name):
    require(row["full_name"] == "queria/" + name and row["status"] == "active"
            and not row["archived_at"] and row["visibility"] == "private"
            and row["public_url"].rstrip("/") == DATA + name, "Unexpected dataset or host")
    return str(UUID(row["id"]))


def store_for(auth, dataset_id):
    require(auth["store"] == f"s3://queria-stg/{dataset_id}/", "Unexpected bucket or prefix")
    require(re.fullmatch(r"https://[a-f0-9]{32}\.r2\.cloudflarestorage\.com", auth["endpoint"]),
            "Unexpected storage endpoint")
    return {
        "AWS_ACCESS_KEY_ID": auth["access_key_id"],
        "AWS_SECRET_ACCESS_KEY": auth["secret_access_key"],
        "AWS_SESSION_TOKEN": auth["session_token"],
        "AWS_REGION": "auto",
        "AWS_ENDPOINT_URL": auth["endpoint"],
    }


def release(binary, source, run, store, settings, read, current):
    """Build on the latest staging commit. Only our own check may be updated."""
    name = source["name"]
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        entry, previous = publish_v2.restore_latest(root, name, read)
        if entry:
            require(previous.get("fdl:message", "").startswith(MARKER)
                    and manifests.dataset_id(previous) == manifests.dataset_id(source), "Not a staging check dataset")
        else:
            require(not current, "Refusing to replace an existing dataset")
        env = {"PATH": os.environ["PATH"], "HOME": folder, "FDL_AUTHOR_NAME": "GitHub Actions"}

        def fdl(*args):
            # No Access, Actions or Queria tokens in subprocesses or their output.
            process = subprocess.run([binary, *args], cwd=root, capture_output=True,
                                     env=env | (settings if args[0] in ("commit", "push", "publish") else {}))
            require(process.returncode == 0, f"fdl {args[0]} failed ({process.returncode})")

        fdl("init", "--name", name)
        package = root / "datapackage.json"
        spec = json.loads(package.read_bytes())
        language = (source.get("languages") or [source.get("language")])[0]
        require(language, "Missing language")
        spec.update({"id": manifests.dataset_id(source), "language": language,
                     "title": MARKER + name, "licenses": ["CC0-1.0"]})
        package.write_text(json.dumps(spec))
        with (root / "staging_check.csv").open("w", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(["dataset", "language", "run"])
            writer.writerow([name, language, run])
        fdl("table", "add", "staging_check.csv")
        fdl("host", "add", store, "--name", "remote", "--url", DATA + name + "/")
        fdl("commit", "--to", "remote", "-m", MARKER + run)
        commit = str(UUID((root / ".fdl/HEAD").read_text().strip()))
        require(commit != current and (not entry or commit != entry["fdl:commit"]), "No new commit")
        fdl("push", "--to", "remote", commit)
        fdl("publish", "--to", "remote", commit)
        latest = publish_v2.latest_entry(name, read)
        require(latest and latest["fdl:commit"] == commit, "Unexpected latest commit")
        require(latest["path"] in manifests.paths(commit), "Unexpected commit path")
        raw = read(latest["path"])
        require("sha256:" + hashlib.sha256(raw).hexdigest() == latest["hash"], "Manifest mismatch")
        manifest = json.loads(raw)
        require(manifest["fdl:commit"] == commit and manifests.dataset_id(manifest) == manifests.dataset_id(source),
                "Unexpected publication")
        [table] = [t for t in manifest["resources"] if manifests.is_table(t) and qualified(t["name"]) == "main.staging_check"]
        [data] = data_files(table, commit, DATA + name + "/", read)
        digest = hashlib.sha256(read(data["path"])).hexdigest()
        require(data["rows"] == 1 and data["hash"] == "sha256:" + digest, "Parquet mismatch")
        return commit


def check(binary, source, run):
    name = source["name"]
    path = "/datasets/queria/" + name
    token = exchange("token")["token"]
    status, result = api("/datasets", {"name": name, "owner": "queria", "visibility": "private"},
                         token, (201, 409))
    if status == 409:
        require(result.get("error", {}).get("code") == "dataset_exists", "Unexpected conflict")
        result = api(path, token=token)[1]
    row = result["dataset"]
    dataset_id = checked_dataset(row, name)
    for step in (1, 2):
        if step == 2:
            token = exchange("token")["token"]
        auth = exchange("r2-credentials", dataset="queria/" + name)
        settings = store_for(auth, dataset_id)
        read, *_ = publish_v2.storage(auth)
        commit = release(binary, source, f"{run}-{step}", auth["store"], settings, read, row["catalog_etag"])
        api(path + "/publish", {"version_id": commit}, token, (200, 201))
        row = api(path, token=token)[1]["dataset"]
        require(checked_dataset(row, name) == dataset_id and row["catalog_etag"] == commit,
                "API did not return the published commit")
        print(f"Verified {name} step {step}: {commit}")


def main():
    env = os.environ
    repo = env["GITHUB_REPOSITORY"]
    require(env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and env["GITHUB_REF"] == "refs/heads/main"
            and repo in SOURCES, "Manual main run required")
    repo_id, name, path = SOURCES[repo]
    require(env["GITHUB_REPOSITORY_ID"] == repo_id, "Wrong repository ID")
    source = json.loads((Path("source") / path).read_bytes())
    require(source["name"] == name and str(UUID(manifests.dataset_id(source))) == manifests.dataset_id(source), "Wrong package")
    check(Path(sys.argv[1]).resolve(), source, env["GITHUB_RUN_ID"] + "-" + env["GITHUB_RUN_ATTEMPT"])


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.exit(str(error))
    except Exception as error:
        # Never log HTTP bodies, signing material or SDK exceptions.
        sys.exit(f"Staging check failed: {type(error).__name__}")
