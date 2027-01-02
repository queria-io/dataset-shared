"""Resolve the FDL tools before any dataset code runs. Requires only Python 3."""
import argparse
import json
import os
import re
from pathlib import Path

POLICY = Path(__file__).with_suffix(".json")


def load(path=POLICY):
    policy = json.loads(path.read_bytes())
    wheels = policy.get("python_wheels", {})
    if wheels.keys() & policy["linux_x86_64"].keys():
        raise ValueError("Ambiguous FDL release")
    for version in wheels:
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise ValueError("Python wheels require a stable FDL version")
    releases = policy["linux_x86_64"] | wheels
    for version, digest in releases.items():
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-z]+\.[0-9]+)?", version):
            raise ValueError(f"Invalid FDL version: {version}")
        if not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError(f"Invalid SHA-256 for FDL {version}")
    for key in ("default", "candidate", "staging_check"):
        if policy[key] not in releases:
            raise ValueError(f"No binary for {key}")
    for repo, version in policy.get("staging_versions", {}).items():
        if not re.fullmatch(r"queria-io/[a-z0-9_.-]+", repo) or version not in wheels:
            raise ValueError(f"Invalid staging wheel for {repo}")
    for repo, entry in policy["repositories"].items():
        if not re.fullmatch(r"queria-io/[a-z0-9_.-]+", repo) or entry.keys() - {"version", "parallel", "readers"}:
            raise ValueError(f"Invalid FDL override: {repo}")
        if entry.get("version", policy["default"]) not in releases:
            raise ValueError(f"No binary for {repo}")
        if type(entry.get("parallel", False)) is not bool or entry.get("readers", "") not in ("", "true", "v1"):
            raise ValueError(f"Invalid publication options for {repo}")
    return policy


def v1_version(policy):
    version = policy.get("python_cli", "")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid python_cli")
    # PyPI still distributes fdl-cli, but 0.51.0 ships only the Rust executable.
    if tuple(map(int, version.split("."))) > (0, 50, 2):
        raise ValueError("python_cli needs Python fdl-cli (through 0.50.2)")
    return version


def version_for(repo, policy=None):
    policy = policy or load()
    return policy["repositories"].get(repo.lower(), {}).get("version", policy["default"])


def resolve(policy, env, directories, staging=False):
    repo = env.get("GITHUB_REPOSITORY", "").lower()
    entry = policy["repositories"].get(repo, {})
    if staging:
        version = policy.get("staging_versions", {}).get(repo, policy["staging_check"])
    else:
        version = version_for(repo, policy)
    if not staging and env.get("FDL_MIGRATED_ID"):
        version = policy.get("migration")
        if version not in policy.get("python_wheels", {}):
            raise ValueError("Missing migration wheel")
    wheel = version in policy.get("python_wheels", {})
    digest = policy["python_wheels" if wheel else "linux_x86_64"][version]
    # Legacy repository settings must never silently select another executable.
    if not staging and (env.get("FDL_V2_VERSION") or env.get("FDL_V2_SHA256")):
        if (env.get("FDL_V2_VERSION"), env.get("FDL_V2_SHA256")) != (version, digest):
            raise ValueError("Remove conflicting FDL_V2_VERSION and FDL_V2_SHA256 Actions variables")
    native = any((d / "datapackage.json").is_file() and not (d / "tabledoc.yml").exists() for d in directories)
    parallel = entry.get("parallel", any(env.get(k, "").lower() == "true" for k in ("FDL_V2", "PLACES_FDL_V2")))
    readers = entry.get("readers", env.get("FDL_V2_READERS", ""))
    if readers not in ("", "true", "v1", "false"):
        raise ValueError("Invalid FDL_V2_READERS")
    return dict(version=version, sha256=digest, artifact="wheel" if wheel else "tar", readers=readers,
                enabled="true" if staging or native or parallel else "false")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--build-cli", action="store_true")
    parser.add_argument("--staging", action="store_true")
    parser.add_argument("--sync-helpers", action="store_true")
    args = parser.parse_args()
    policy = load()
    if args.sync_helpers:
        # PEP 723 is read by uv before the script itself can read the policy.
        path = POLICY.with_name("publish_v2.py")
        text, count = re.subn(r'fdl-cli==[0-9.]+', 'fdl-cli==' + v1_version(policy), path.read_text())
        if count != 1:
            raise ValueError(f"Expected one fdl-cli pin in {path.name}")
        path.write_text(text)
        return
    if args.build_cli:
        print(v1_version(policy))
        return
    dirs = [Path(d) for d in os.getenv("DIRECTORIES", "").split()] or [Path.cwd()]
    result = resolve(policy, os.environ, dirs, args.staging)
    print(json.dumps(result))
    if output := os.getenv("GITHUB_OUTPUT"):
        with open(output, "a") as stream:
            for key, value in result.items():
                print(f"{key}={value}", file=stream)


if __name__ == "__main__":
    main()
