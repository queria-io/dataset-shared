"""Opt-in input contract for a single native build, before uv is available."""

from concurrent.futures import ThreadPoolExecutor
from email.parser import BytesParser
from email.utils import parsedate_to_datetime, format_datetime
import hashlib
import ipaddress
import json
import os
import re
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from uuid import UUID

import dbt_select as dbt

CONFIG = Path("scripts/inputs.json")
LIMIT = 32 * 1024 * 1024


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate field")
    return dict(pairs)


def sources():
    spec = json.loads(CONFIG.read_bytes(), object_pairs_hook=unique)
    if (set(spec) - {"upstreams"} != {"version", "git", "https"} or type(spec["version"]) is not int
            or spec["version"] != 1 or spec["git"] is not True):
        raise ValueError("expected version 1, git=true and https")
    urls = spec["https"]
    if (not isinstance(urls, list) or len(urls) > 12 or not all(isinstance(u, str) for u in urls)
            or len(set(urls)) != len(urls)):
        raise ValueError("expected up to 12 distinct URLs")
    for url in urls:
        host(url)
    datasets = spec.get("upstreams", [])
    if (not isinstance(datasets, list) or len(datasets) > 16
            or not all(isinstance(d, str) and re.fullmatch(r"queria/[a-z0-9_]{1,100}", d)
                       for d in datasets) or len(set(datasets)) != len(datasets)):
        raise ValueError("expected up to 16 distinct public queria/dataset names")
    return urls, datasets


def host(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.netloc != parsed.hostname
            or parsed.fragment or not url.isascii() or not re.fullmatch(r"[a-z0-9.-]+", parsed.netloc)
            or any(ord(c) <= 32 for c in url)):
        raise ValueError("expected public HTTPS without credentials or fragment")
    return parsed.hostname


def conditional(headers):
    tag = headers.get("ETag", "")
    if re.fullmatch(r'"[!#-~]{1,256}"', tag):
        return "If-None-Match: " + tag
    if tag:
        return None
    # Do not rely on a timestamp with ambiguous second-level precision.
    try:
        modified = parsedate_to_datetime(headers.get("Last-Modified", ""))
        date = parsedate_to_datetime(headers.get("Date", ""))
        if (date - modified).total_seconds() >= 60:
            return "If-Modified-Since: " + format_datetime(modified, usegmt=True)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def validator_path(url):
    folder = os.getenv("FDL_INPUT_STATE")
    if folder:
        return Path(folder) / ("validator-" + hashlib.sha256(url.encode()).hexdigest() + ".json")


def previous(path):
    if path and path.is_file():
        try:
            record = json.loads(path.read_bytes())
            header, digest = record["header"], record["digest"]
            if (re.fullmatch(r'If-None-Match: "[!#-~]{1,256}"(?:, "[!#-~]{1,256}"){0,3}|If-Modified-Since: [a-zA-Z0-9 :,]{29}', header)
                    and re.fullmatch("[0-9a-f]{64}", digest)):
                return header, digest
        except (ValueError, KeyError, OSError, TypeError):
            pass
    return None, None


def download(url, budget, timeout):
    # Pin a public address and reject redirects. No runner credentials or proxy.
    domain = host(url)
    address = socket.getaddrinfo(domain, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    if not ipaddress.ip_address(address).is_global or ipaddress.ip_address(address).is_multicast:
        raise ValueError("non-public address")
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "body"
        headers = Path(folder) / "headers"
        path = validator_path(url)
        header, old_digest = previous(path)
        deadline = time.monotonic() + timeout
        command = [
            "curl", "-q", "--silent", "--fail", "--globoff", "--proto", "=https",
            "--resolve", f"{domain}:443:{address}",
            "--max-filesize", str(budget), "--output", str(file), "--write-out", "%{http_code}",
            "--dump-header", str(headers), *(["--header", header] if header else []),
        ]

        def request(*args):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("input budget exceeded")
            return subprocess.check_output(
                [*command, *args, "--max-time", str(remaining), "--", url],
                env={"PATH": os.environ["PATH"]}, timeout=remaining + 1)

        def response_headers():
            block = headers.read_bytes().strip().split(b"\r\n\r\n")[-1]
            return BytesParser().parsebytes(block.partition(b"\n")[2])

        # On replicated origins a different mirror may answer each request.
        # HEAD can validate known bytes without transferring an unrecognised body.
        prefix = "If-None-Match: "
        if header and header.startswith(prefix):
            try:
                status = request("--head")
            except subprocess.CalledProcessError:
                status = None  # HEAD not supported. Keep the conditional GET.
            if status == b"304":
                print("Input unchanged (HTTP 304, no body).")
                return old_digest, 0
            if status == b"200":
                tag = response_headers().get("ETag")
                if tag in header[len(prefix):].split(", "):
                    print("Input unchanged (HEAD matched strong ETag, no body).")
                    return old_digest, 0
            file.unlink(missing_ok=True)
        status = request()
        if status == b"304" and header:
            print("Input unchanged (HTTP 304, no body).")
            return old_digest, 0
        if status != b"200" or not 0 < file.stat().st_size <= budget:
            raise ValueError("incomplete response")
        digest = dbt.digest(file)
        if path:
            current = conditional(response_headers())
            # Mirrors may serve identical bytes with different strong tags.
            if (current and current.startswith(prefix) and digest == old_digest
                    and header.startswith(prefix)):
                tags = [current[len(prefix):], *header[len(prefix):].split(", ")]
                current = prefix + ", ".join(list(dict.fromkeys(tags))[:4])
            if current:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(dict(header=current, digest=digest)))
            else:
                path.unlink(missing_ok=True)
        print(f"Input checked (HTTP 200, {file.stat().st_size} bytes).")
        return digest, file.stat().st_size


def upstream_commit(dataset, deadline):
    # The gateway resolves the live release, even if its catalog was reused.
    # Never inherit runner credentials, curlrc, redirects or a proxy.
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise ValueError("input budget exceeded")
    url = f"https://data.queria.io/datasets/{dataset}/metadata.db"
    pin = os.getenv("FDL_STAGE_E_STAT") if os.getenv("FDL_V2_STORE") and dataset == "queria/e_stat" else None
    if pin:
        url += "?v=" + str(UUID(pin))
    response = subprocess.check_output([
        "curl", "-q", "--silent", "--fail", "--globoff", "--proto", "=https",
        "--head", "--header", "Cache-Control: no-cache", "--max-time", str(seconds),
        "--write-out", "%{http_code}", "--",
        url,
    ], env={"PATH": os.environ["PATH"]}, timeout=seconds + 1)
    block = response[:-3].strip().split(b"\r\n\r\n")[-1]
    versions = BytesParser().parsebytes(block.partition(b"\n")[2]).get_all("FDL-Version", [])
    if (response[-3:] != b"200" or len(versions) != 1
            or str(UUID(versions[0])) != versions[0] or not UUID(versions[0]).int):
        raise ValueError("unverified upstream commit")
    if pin and versions[0] != pin:
        raise ValueError("unexpected staging catalog")
    print(f"Upstream {dataset} verified (HEAD): {versions[0]}")
    return versions[0]


def verify_upstreams(datasets, deadline):
    """Old dbt profiles read metadata.db. Its HEAD can lag a migrated version index."""
    import pinned_inputs

    def verify(dataset):
        name = dataset.split("/")[1]
        raw = pinned_inputs.fetch(name, "datapackage.json", deadline, 2**20)
        pin = os.getenv("FDL_STAGE_E_STAT") if name == "e_stat" and os.getenv("FDL_V2_STORE") else None
        item = pinned_inputs.ducklake_input(name, raw, pin) if raw is not None else None
        commit = upstream_commit(dataset, deadline)
        if item and item["commit"] != commit:
            raise ValueError(f"stale metadata.db for {dataset}")
        return commit

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip(datasets, pool.map(verify, datasets)))


def external(selected=None):
    budget, deadline = LIMIT, time.monotonic() + 30
    hashes = {}
    urls, datasets = sources()
    import pinned_inputs
    pinned_inputs.guard_repository_lock()
    if json.loads(Path("datapackage.json").read_bytes()).get("fdl:dependencies"):
        raise ValueError("legacy FDL dependencies cannot authorize a skip")
    if pinned_inputs.declarations():
        if datasets:
            raise ValueError("declare dependencies only once")
        hashes["dependencies"] = pinned_inputs.resolve(deadline)
        if selected is not None:
            selected.update(hashes["dependencies"])
    if datasets:
        hashes.update(verify_upstreams(datasets, deadline))
    for url in urls:
        seconds = int(deadline - time.monotonic())
        if seconds <= 0 or budget <= 0:
            raise ValueError("input budget exceeded")
        hashes[url], size = download(url, budget, seconds)
        budget -= size
    return hashes


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def fingerprint(repo, name, wheel, inputs):
    if not wheel or git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("expected a clean checkout and a wheel checksum")
    git("ls-files", "--error-unmatch", str(CONFIG))
    paths = dbt.build_files() | {Path("shared/scripts/declared_inputs.py"),
                                 Path("shared/scripts/install-fdl.sh")}
    paths.add(Path("shared/scripts/pinned_inputs.py"))
    paths.update(Path("shared").glob("*.py"))
    paths.update(p for p in Path("shared/macros").rglob("*") if p.is_file())
    files = {str(p): dbt.digest(p) for p in sorted(paths)}
    data = [repo, name, git("rev-parse", "HEAD^{tree}"), wheel, files, inputs]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def state_path():
    return Path(os.environ["FDL_INPUT_STATE"]) / "declared-v1.json"


def matches(key, name, latest):
    path = state_path()
    if not path.is_file():
        return False
    cached = json.loads(path.read_bytes())
    return (cached.get("fingerprint") == key and cached.get("name") == name
            and str(UUID(cached["commit"])) == latest(name))


def save():
    # Only called after a full, successful native publish. Never bless a source
    # that changed while the build was running.
    if external_digest() != os.environ["FDL_INPUT_EXTERNAL"]:
        raise ValueError("sources changed during build")
    commit = (Path(os.environ["FDL_SOURCE"]) / ".fdl/HEAD").read_text().strip()
    name = json.loads(Path("datapackage.json").read_bytes())["name"]
    state = dict(name=name, commit=str(UUID(commit)), fingerprint=os.environ["FDL_INPUT_KEY"])
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(path)


def external_digest(selected=None):
    return hashlib.sha256(json.dumps(external(selected), sort_keys=True).encode()).hexdigest()


if __name__ == "__main__":
    try:
        save()
    except Exception as error:
        print(f"Input state not saved ({type(error).__name__}).")
