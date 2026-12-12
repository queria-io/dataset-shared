"""Whether a version that a build committed and uploaded can go to apply as it is.

README.md「保存だけやり直す」. fdl push uploads the version before it moves apply, so a
push that failed at the move (the host gave no answer in time) leaves the version in the
dataset with no branch at it. The Apply run with push_version moves apply there without
building again, when this says it may.

Usage: python push_version.py <remote> <version ID>

Prints one of:
  forward    the version was committed on apply's head: moving apply there loses nothing
  current    apply holds the version already (an earlier try moved it)
Otherwise it says why on stderr and exits with 1.
"""

from __future__ import annotations

import sys

APPLY = "refs/heads/apply"


def decide(store, version_id: str) -> str:
    """forward or current; raises ValueError with the reason otherwise."""
    from fdl import layout, repo

    try:
        layout.check_version_id(version_id)
    except layout.LayoutError as exc:
        raise ValueError(f"{version_id!r} is not a version ID: {exc}") from exc
    try:
        version = repo.read_version(store, version_id)
    except repo.RepoError as exc:
        raise ValueError(f"{version_id} is not in the dataset (its push may have stopped before uploading it): {exc}") from exc
    head = repo.head(store, APPLY)
    if head is None:
        raise ValueError("apply holds no version yet: run the Apply to build")
    if head.id == version.id:
        return "current"
    if list(version.parents[:1]) == [head.id]:
        return "forward"
    if [base.id for base in repo.merge_bases(store, head, version)] == [version.id]:
        return "current"
    raise ValueError(
        f"{version_id} was not committed on apply's head {head.id} (apply moved since): run the Apply to build again"
    )


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.split("\n\n")[2], file=sys.stderr)
        return 2
    from fdl.stores import open_store

    try:
        print(decide(open_store(argv[0]), argv[1]))
    except ValueError as exc:
        print(f"push_version: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
