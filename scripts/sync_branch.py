"""Whether the build may bring the apply branch into main by itself.

Usage:
  python sync_branch.py <remote> [<main version>]
  python sync_branch.py --default-branch <remote>  print the branch HEAD names (refs/heads/<name>)

The build runs on refs/heads/apply, which only ever holds versions built from
this repository's code. The code is where the description is changed, so main
holds nothing apply lacks unless someone pushed to it directly or merged
another branch into it. "main" here is the dataset's default branch, the
branch HEAD names (refs/heads/main unless it was changed). Prints one of:

  new      main does not exist yet
  start    main exists and the apply branch does not: start it at main
  current  main already holds all of apply: nothing to do
  auto     main holds nothing but what earlier builds brought: merge apply into it
  diverged main has changes of its own since the last build: leave main as it is
"""

from __future__ import annotations

import sys
import time

from fdl import refs, repo
from fdl.stores import StoreError, open_store

#: Seconds to wait before each new attempt after the host answers 5xx.
RETRY_DELAYS = (2, 5, 15)


def with_retries(run, delays=RETRY_DELAYS, sleep=time.sleep):
    """Run ``run``, again after each of ``delays`` while the host answers 5xx.

    Everything here only reads, so asking again is safe. Any other answer
    (not found, refused) is raised at once.
    """
    try:
        return run()
    except StoreError as exc:
        if not delays or (getattr(exc, "status", None) or 0) < 500:
            raise
        print(f"{exc}; trying again in {delays[0]}s", file=sys.stderr)
        sleep(delays[0])
        return with_retries(run, delays[1:], sleep)


def merge_base(store, main, apply):
    """The latest apply version main holds: main itself, or one a merge in its history took.

    apply only grows by first parent, and main reaches it through its own
    first parents and the merges that took apply in, so this walks main back
    only past the changes made since, not the whole history.
    """
    version = main
    while version is not None:
        if repo.in_history(store, version.id, apply):
            return version
        for merged in version.parents[1:]:
            if repo.in_history(store, merged, apply):
                return repo.read_version(store, merged)
        version = repo.read_version(store, version.parents[0]) if version.parents else None
    return None


def decide(store, main_id: str | None = None) -> str:
    """Judge ``main_id`` (the version a clone of main got), or main as it is now.

    Judging the version the merge will build on keeps a push to main between
    the judgment and the clone from being merged unseen.
    """
    apply = repo.head(store, "refs/heads/apply")
    main = repo.read_version(store, main_id) if main_id else repo.head(store)
    if main is None:
        return "new"
    if apply is None:
        return "start"
    # Nothing new on apply (the build changed nothing): main may hold changes of
    # its own, but there is nothing to bring in or ask about.
    base = merge_base(store, main, apply)
    if base is not None and base.id == apply.id:
        return "current"
    # main is a merge of a version on apply (a build's merge, or apply merged
    # into main by hand), or main is behind apply. apply only ever grows
    # by first parent, so both walk its first-parent history, which stops at the
    # version's seq instead of reading every version behind apply. A merge of an
    # older apply version still counts, so a run that pushed apply and stopped
    # before the merge does not leave every later build diverged.
    if any(repo.in_history(store, merged, apply) for merged in main.parents[1:]):
        return "auto"
    if repo.in_history(store, main.id, apply):
        return "auto"
    return "diverged"


def default_branch(store) -> str:
    """The branch HEAD names (``refs/heads/<name>``), whether or not it holds a version yet.

    In the fdl-cli the build pins, fdl clone without --branch takes refs/heads/main
    whatever HEAD names, so the build names this branch to it and to fdl branch.
    """
    name = refs.resolve(store)[0]
    if not name.startswith("refs/heads/"):
        raise SystemExit(f"HEAD names {name}, which is not a branch")
    return name


if __name__ == "__main__":
    if sys.argv[1] == "--default-branch":
        print(with_retries(lambda: default_branch(open_store(sys.argv[2]))))
    else:
        print(with_retries(lambda: decide(open_store(sys.argv[1]), *sys.argv[2:3])))
