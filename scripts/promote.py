"""Move the branch stable to the newest commit of main that the datasets trying it first built with.

README.md「どのコミットの dataset-shared で動くか」. The Apply of the datasets in CANARIES
checks out main; the Apply of every other dataset checks out stable (sync.yml). When the
latest build of each canary succeeded, the commits main held before the earliest of those
builds started have been used by all of them, so stable moves to the newest of those.

Only scheduled and manual runs count: a push run may stop before building. stable only
moves forward. A canary whose latest build failed keeps stable where it is.

Usage: python promote.py            move stable as above
       python promote.py <sha>      move stable to this commit of main without waiting for
                                    the canaries (a fix every dataset needs now)
GITHUB_TOKEN needs contents: write on this repository. GITHUB_REPOSITORY names it.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

CANARIES = ("dataset-gtfs-data", "dataset-jgrants", "dataset-wikipedia")
OWNER = "queria-io"
BUILDS = ("schedule", "workflow_dispatch")


def api(path: str, method: str = "GET", body: dict | None = None):
    request = urllib.request.Request(
        f"https://api.github.com/{path}",
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def tried(runs: dict[str, list[dict]]) -> tuple[str | None, list[str]]:
    """When the earliest of the canaries' latest builds started, and the canaries that hold stable back.

    ``runs`` holds each canary's completed runs, the newest first. The times are GitHub's
    (ISO 8601 in UTC), so they compare as text.
    """
    latest = {
        name: next((r for r in own if r["event"] in BUILDS and r["conclusion"] in ("success", "failure")), None)
        for name, own in runs.items()
    }
    held = [name for name, run in latest.items() if run is None or run["conclusion"] != "success"]
    return (None if held else min(run["run_started_at"] for run in latest.values())), held


def move(repository: str, sha: str) -> str:
    """Move stable forward to ``sha``. Says what was done.

    The first time stable is made at main's head, which every dataset built with until then.
    """
    try:
        current = api(f"repos/{repository}/git/ref/heads/stable")["object"]["sha"]
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        sha = api(f"repos/{repository}/git/ref/heads/main")["object"]["sha"]
        api(f"repos/{repository}/git/refs", "POST", {"ref": "refs/heads/stable", "sha": sha})
        return f"made stable at {sha}"
    if api(f"repos/{repository}/compare/{current}...{sha}")["status"] != "ahead":
        return f"stable stays at {current}"
    api(f"repos/{repository}/git/refs/heads/stable", "PATCH", {"sha": sha, "force": False})
    return f"moved stable from {current} to {sha}"


def main(argv: list[str]) -> None:
    repository = os.environ["GITHUB_REPOSITORY"]
    if argv and argv[0]:
        sha = argv[0]
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            sys.exit(f"not a full commit SHA: {sha}")
        if api(f"repos/{repository}/compare/{sha}...main")["status"] not in ("ahead", "identical"):
            sys.exit(f"{sha} is not a commit of main")
        print(move(repository, sha))
        return
    runs = {
        name: api(f"repos/{OWNER}/{name}/actions/workflows/sync.yml/runs?status=completed&per_page=50")["workflow_runs"]
        for name in CANARIES
    }
    since, held = tried(runs)
    if since is None:
        print(f"::warning::stable is not moved: the latest build of {', '.join(held)} did not succeed")
        return
    commits = api(f"repos/{repository}/commits?sha=main&until={urllib.parse.quote(since)}&per_page=1")
    print(f"every canary built after {since}: {move(repository, commits[0]['sha'])}")


if __name__ == "__main__":
    main(sys.argv[1:])
