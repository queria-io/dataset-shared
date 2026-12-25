"""Whether a newer run of the same workflow builds this branch, so this run need not.

Usage:
  python superseded.py    print the newer commit when its run of this workflow is
                          waiting, running or has succeeded (in GitHub Actions only)

The Apply runs one at a time and does not cancel the run in progress: cutting a push
short leaves the published catalog and its data files half matched. Runs that arrive
meanwhile wait in turn. One a push started builds the commit of that push; a manual or
scheduled one builds the branch's head when its job starts. A push run whose
branch has moved on since, and whose newer commit has its own run of this workflow,
stops before building: that run builds the newer code. Once a run has started
building it is not asked again, so a build that finished is always pushed.

Only a run started by a push stops: a scheduled or manual run always builds. It
answers nothing (and the build goes on) when it cannot tell: outside GitHub
Actions, for a tag or a pull request, when the branch has not moved, when the newer
commit started no run of this workflow (a change the workflow's paths-ignore leaves
out) or its run was cancelled or failed, and when GitHub cannot be read (a private
repository: the Apply checks out without a token, so this reads without one).

With FDL_CHANGED_DIRECTORIES=1 the workflow builds, on a push, only the directories
that push changed, so the newer run builds this one only when a later commit changed
it. The run then stops only when the current directory differs between the two
commits, and goes on when they cannot be compared.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request

API = "https://api.github.com"
SHA = re.compile(r"[0-9a-f]{40}")
#: Run states that mean the newer run will build, or has built, the branch.
WAITING = {"queued", "in_progress", "waiting", "pending", "requested"}


def branch_head(repository: str, ref: str) -> str | None:
    """The commit ``ref`` points at on GitHub now, or None when it cannot be read."""
    listed = subprocess.run(
        ["git", "ls-remote", f"https://github.com/{repository}.git", ref],
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        timeout=60,
    )
    if listed.returncode:
        return None
    for line in listed.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if name == ref and SHA.fullmatch(sha):
            return sha
    return None


def runs_of(repository: str, sha: str) -> list[dict]:
    """The workflow runs GitHub has for ``sha``."""
    request = urllib.request.Request(
        f"{API}/repos/{repository}/actions/runs?head_sha={sha}&per_page=100",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "queria-build"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response).get("workflow_runs") or []


def builds(run: dict, workflow_path: str) -> bool:
    """Whether ``run`` is a run of the workflow at ``workflow_path`` that builds or has built."""
    if run.get("path") != workflow_path:
        return False
    if run.get("status") in WAITING:
        return True
    return run.get("status") == "completed" and run.get("conclusion") == "success"


def directory_changed(repository: str, sha: str, newer: str) -> bool:
    """Whether the current directory differs between ``sha`` and ``newer``."""
    # The Apply checks out one commit only, so the newer one is fetched first.
    subprocess.run(
        ["git", "fetch", "--quiet", "--depth=1", f"https://github.com/{repository}.git", newer],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        timeout=120,
    )
    compared = subprocess.run(["git", "diff", "--quiet", sha, newer, "--", "."], capture_output=True, timeout=60)
    if compared.returncode not in (0, 1):
        raise OSError(f"git diff {sha} {newer} failed")
    return compared.returncode == 1


def superseded(env: dict[str, str], head=branch_head, runs=runs_of, changed=directory_changed) -> str | None:
    """The newer commit whose run builds this branch, or None to go on building."""
    # Only a push run stops. A scheduled or manual run builds for itself (the source's
    # update, or --allow-empty), which a later push run may not do: one that changed
    # only the description makes a version without building.
    if env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_REF_TYPE") != "branch":
        return None
    if env.get("GITHUB_EVENT_NAME") != "push":
        return None
    repository, ref, sha = env.get("GITHUB_REPOSITORY", ""), env.get("GITHUB_REF", ""), env.get("GITHUB_SHA", "")
    # GITHUB_WORKFLOW_REF names the calling workflow: owner/repo/.github/workflows/x.yml@refs/heads/main
    workflow_path = env.get("GITHUB_WORKFLOW_REF", "").split("@", 1)[0].removeprefix(f"{repository}/")
    if not (repository and ref and SHA.fullmatch(sha) and workflow_path.startswith(".github/workflows/")):
        return None
    try:
        newer = head(repository, ref)
        if newer is None or newer == sha:
            return None
        if not any(builds(run, workflow_path) for run in runs(repository, newer)):
            return None
        if env.get("FDL_CHANGED_DIRECTORIES") == "1" and not changed(repository, sha, newer):
            return None
        return newer
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"could not tell whether a newer run builds {ref}: {error}", file=sys.stderr)
        return None


def main() -> int:
    newer = superseded(dict(os.environ))
    if newer:
        print(newer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
