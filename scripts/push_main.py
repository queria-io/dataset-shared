"""Push a merge to main, and finish it when the host's answer timed out or was a 5xx."""

import json
import re
import subprocess
import sys
import time

from fdl import repo
from fdl.stores import open_store

# Seconds before each further try after a 5xx
WAITS = (60, 120)


def push(working: str, branch: str) -> int:
    command = ["fdl", "push", working]
    result = run(command)
    # The host failed, whether or not it moved the ref. The same push moves the ref only from
    # where it was read, and finds it when it already moved, so it is safe to send again.
    for wait in WAITS:
        if not result.returncode or not re.search(rf"PUT {re.escape(branch)}: 5\d\d\b", result.stderr):
            break
        print(f"trying the same push again in {wait} s", file=sys.stderr)
        time.sleep(wait)
        result = run(command)
    if not result.returncode or f"PUT {branch}: no answer in " not in result.stderr:
        return result.returncode

    # A true merge has a pending commit. A fast-forward has its target in base.
    status = json.loads(subprocess.check_output(["fdl", "status", working, "--json"]))
    candidate = status["pending"] or status["base"]
    if not candidate or status["ref"] != branch:
        return result.returncode
    remote = repo.head(open_store(status["remote"]), branch)
    if remote is None or remote.id != candidate:
        print(f"{branch} does not point to {candidate}; stopping", file=sys.stderr)
        return result.returncode

    # The same fdl push finishes the host's work and refreshes the refs index.
    # Never re-merge: apply may have advanced since the original attempt.
    print(f"{branch} already points to {candidate}; finishing the same push once", file=sys.stderr)
    return subprocess.run(command).returncode


def run(command: list[str]) -> subprocess.CompletedProcess:
    result = subprocess.run(command, stderr=subprocess.PIPE, text=True)
    sys.stderr.write(result.stderr)
    return result


if __name__ == "__main__":
    sys.exit(push(*sys.argv[1:]))
