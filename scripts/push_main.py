"""Finish a merge whose ref update reached the host but whose answer timed out."""

import json
import subprocess
import sys

from fdl import repo
from fdl.stores import open_store


def push(working: str, branch: str) -> int:
    command = ["fdl", "push", working]
    result = subprocess.run(command, stderr=subprocess.PIPE, text=True)
    sys.stderr.write(result.stderr)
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


if __name__ == "__main__":
    sys.exit(push(*sys.argv[1:]))
