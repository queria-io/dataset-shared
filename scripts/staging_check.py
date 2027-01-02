# /// script
# requires-python = ">=3.13"
# dependencies = ["boto3==1.45.7", "duckdb==2.0.1", "fastavro==1.12.1", "pyyaml>=6,<7"]
# ///
"""Manual staging-only two-version FDL check. No production or local token fallback."""

import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID, uuid5

import manifests
import upstreams
import publish_v2
import queria_token
from r2_preflight import measure

API = "https://stg.queria.io/api"
DATA = "https://data-stg.queria.io/datasets/queria/"
INPUT_ONLY = {
    "queria-io/dataset-area-stats": ("1443691854", "area_stats", "datapackage.json"),
    "queria-io/dataset-gov-documents": ("1457275742", "gov_documents", "datapackage.json"),
    "queria-io/deflator": ("1480251208", "deflator", "datapackage.json"),
    "queria-io/dataset-area-classification": ("1480497257", "area_classification", "datapackage.json"),
    "queria-io/dataset-world-area-profile": ("1512244575", "world_area_profile", "datapackage.json"),
    "queria-io/dataset-lg-code": ("1258891264", "lg_code", "datapackage.json"),
    "queria-io/dataset-jla": ("1512217236", "jla", "datapackage.json"),
    "queria-io/dataset-zipcode": ("1187700370", "zipcode", "datapackage.json"),
    "queria-io/dataset-imi": ("1430381235", "imi", "datapackage.json"),
}
SOURCES = {
    "queria-io/dataset-calendar": ("1188632800", "calendar", "datapackage.json"),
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
    with measure("oidc_" + path):
        oidc = queria_token._github_oidc_token(audience)
    require(oidc, "GitHub OIDC required")
    with measure("exchange_" + path):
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


def sample_rows(name):
    if name == "calendar":
        url = "https://www8.cao.go.jp/chosei/shukujitsu/syukujitsu.csv"
        with build_opener(NoRedirect()).open(url, timeout=30) as response:
            rows = csv.reader(io.StringIO(response.read().decode("cp932")))
            next(rows)
            return [(date, title) for date, title in rows]
    if name == "vocabulary":
        with Path("source/data_elements.csv").open(encoding="utf-8-sig", newline="") as file:
            return [(row["name"], row["title"]) for row in csv.DictReader(file)]
    return None


def staging_source(source):
    name = source["name"]
    rows = sample_rows(name)
    if rows is None:
        return source
    require(len(rows) > 1 and all(key and title for key, title in rows), "Invalid sample")
    # Keep the staging package distinct from the source package even when both exist.
    target = name + "_staging"
    return manifests.canonical_id(source) | {"name": target, "id": str(uuid5(UUID(manifests.dataset_id(source)), target)),
                     "sample": rows}


def verify_sample(raw, rows, root):
    import duckdb
    path = root / "verified.parquet"
    path.write_bytes(raw)
    with duckdb.connect() as db:
        actual = db.execute("SELECT item, label FROM read_parquet(?)", [str(path)]).fetchall()
    require(sorted(actual) == sorted(rows), "Sample values differ")


def release(binary, source, run, store, settings, read, current, *, step):
    """Build on the latest staging commit. Only our own check may be updated."""
    from published_files import data_files, qualified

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
                     "title": MARKER + name, "licenses": source.get("licenses", ["CC0-1.0"])})
        if source.get("sample"):
            spec["description"] = MARKER + run.rsplit("-", 1)[0]
            spec["sources"] = source["sources"]
        package.write_text(json.dumps(spec))
        rows = source.get("sample")
        if rows and step == 2:
            rows = rows[:-1]
        with (root / "staging_check.csv").open("w", newline="") as file:
            writer = csv.writer(file)
            if rows:
                writer.writerow(["item", "label"])
                writer.writerows(rows)
            else:
                writer.writerow(["dataset", "language", "run"])
                writer.writerow([name, language, run])
        types = ["--type", "item=string", "--type", "label=string"] if rows else []
        add = ("add",) if upstreams.install_command(binary) == "install" else ("table", "add")
        fdl(*add, "staging_check.csv", *types)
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
        raw = read(data["path"])
        digest = hashlib.sha256(raw).hexdigest()
        require(data["rows"] == (len(rows) if rows else 1) and data["hash"] == "sha256:" + digest, "Parquet mismatch")
        if rows:
            verify_sample(raw, rows, root)
            print(f"Verified {len(rows)} rows")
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
        commit = release(binary, source, f"{run}-{step}", auth["store"], settings, read, row["catalog_etag"], step=step)
        api(path + "/publish", {"version_id": commit}, token, (200, 201))
        row = api(path, token=token)[1]["dataset"]
        require(checked_dataset(row, name) == dataset_id and row["catalog_etag"] == commit,
                "API did not return the published commit")
        print(f"Verified {name} step {step}: {commit}")


def main():
    env = os.environ
    repo = env["GITHUB_REPOSITORY"]
    declared = env.get("STG_INPUTS") == "true"
    allowed = SOURCES | INPUT_ONLY if declared else SOURCES
    require(env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and env["GITHUB_REF"] == "refs/heads/main"
            and repo in allowed, "Manual main run required")
    repo_id, name, path = allowed[repo]
    require(env["GITHUB_REPOSITORY_ID"] == repo_id, "Wrong repository ID")
    source = json.loads((Path("source") / path).read_bytes())
    require(source["name"] == name and str(UUID(manifests.dataset_id(source))) == manifests.dataset_id(source), "Wrong package")
    if declared:
        require(name != "insee", "Unsupported input check")
        if env.get("STG_INPUT_CACHE_RUN") not in (None, "", "seed"):
            from staging_inputs import replay
            with measure("total"):
                return replay((Path("source") / path).resolve().parent, source)
        from staging_inputs import run
        return run(Path(sys.argv[1]).resolve(), (Path("source") / path).resolve().parent, source)
    if env.get("STG_FULL_BUILD") == "true" and name in ("calendar", "vocabulary"):
        from staging_full import run
        return run(Path(sys.argv[1]).resolve(), (Path("source") / path).resolve().parent,
                   source, env["GITHUB_RUN_ID"])
    check(Path(sys.argv[1]).resolve(), staging_source(source), env["GITHUB_RUN_ID"] + "-" + env["GITHUB_RUN_ATTEMPT"])


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.exit(str(error))
    except Exception as error:
        # Never log HTTP bodies, signing material or SDK exceptions.
        sys.exit(f"Staging check failed: {type(error).__name__}")
