"""Make the dataset on Queria when it is not there yet, so a new dataset needs no step by hand.

Usage:
  python create_dataset.py <remote> <public|private>

remote is https://<host>/datasets/<handle>/<name>/. A dataset that exists is left as it is:
its visibility is not changed. scripts/build-fdl.sh calls this when FDL_CREATE is set.

Exit codes: 0 the dataset is there; 1 it could not be made; 2 wrong arguments.
"""

from __future__ import annotations

import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import queria_token

# The host remembers for 60 seconds that a dataset is not there, so the read before the
# making hides the new dataset from the clone that follows.
WAIT_SECONDS = 120
POLL_SECONDS = 5


def owner_and_name(remote: str) -> tuple[str, str]:
    """The handle and the dataset name in the remote's path."""
    parts = urllib.parse.urlsplit(remote).path.strip("/").split("/")
    if len(parts) != 3 or parts[0] != "datasets":
        raise ValueError(f"{remote} is not https://<host>/datasets/<handle>/<name>/")
    return parts[1], parts[2]


def missing(remote: str, token: str | None = None) -> bool:
    """Whether the host answers 404 for the dataset. Without a token a private one does too: making it then answers 409.

    Any other failure is left for the clone that follows, which says what is wrong.
    """
    request = urllib.request.Request(f"{remote.rstrip('/')}/HEAD", headers={"User-Agent": "queria-build/create"})
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        urllib.request.urlopen(request, timeout=30).close()
    except urllib.error.HTTPError as exc:
        return exc.code == 404
    except OSError:
        return False
    return False


def create(remote: str, visibility: str, token: str) -> bool:
    """Make the dataset. False when it already exists."""
    owner, name = owner_and_name(remote)
    base = os.environ.get("QUERIA_API_URL") or "https://queria.io"
    try:
        queria_token._post(
            f"{base.rstrip('/')}/api/datasets",
            {"owner": owner, "name": name, "visibility": visibility},
            {"Authorization": f"Bearer {token}"},
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 409 and b"dataset_exists" in exc.read():
            return False
        raise
    return True


def wait_until_there(remote: str, token: str) -> bool:
    """Wait for the host to serve the dataset just made. False when it still answers 404 after WAIT_SECONDS."""
    deadline = time.monotonic() + WAIT_SECONDS
    while missing(remote, token):
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)
    return True


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("public", "private"):
        print(__doc__, file=sys.stderr)
        return 2
    remote, visibility = argv
    if not missing(remote):
        return 0
    token = queria_token.token()
    if not token:
        print(f"create_dataset: {remote} does not exist and there is no token to make it with", file=sys.stderr)
        return 1
    try:
        created = create(remote, visibility, token)
    except OSError as exc:
        print(f"create_dataset: could not make {remote} ({exc})", file=sys.stderr)
        return 1
    if created:
        print(f"::notice::made the {visibility} dataset {'/'.join(owner_and_name(remote))}")
        if not wait_until_there(remote, token):
            print(f"create_dataset: made {remote}, but it cannot be read yet. Run the build again", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
