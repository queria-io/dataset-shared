"""Whether this build may skip running the dataset's code: since the last build, the
repository changed nothing but the description and the GitHub Actions settings.

Usage:
  python built_from.py trailer               print the trailers that record this checkout (in GitHub Actions only)
  python built_from.py carry <remote>        print the trailers apply's head records (for a version of the description alone)
  python built_from.py check <remote>        when only the description changed since apply was last built,
                                            print the commit it was built from
                                            (also when only .github/ changed besides)
  python built_from.py carry-v2 <manifest>   the same two for a build from an FDL v2 version, whose
  python built_from.py check-v2 <manifest>   manifest build_v2.py leaves in .fdl/parent.json

Each version the build makes records in its message the commit whose code made its
data (`Built-From: <sha>`, a trailer as in Git). A version made from the description
alone keeps the commit of the build before it, so the head of apply always tells
which code its data came from. When the repository changed only description files
and .github/ since that commit, the data would come out the same: the build commits
the new description on the data it already has (or nothing, when the description is
the same).

Each version also records the commit of dataset-shared it was built with
(`Shared-From: <sha>`), whose macros reach the models: changed_models.py runs only the
models that changed when those macros are the same.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

TRAILER = "Built-From"
_TRAILER = re.compile(rf"^{TRAILER}: ([0-9a-f]{{40}})$", re.MULTILINE)
SHARED_TRAILER = "Shared-From"
_SHARED_TRAILER = re.compile(rf"^{SHARED_TRAILER}: ([0-9a-f]{{40}})$", re.MULTILINE)
#: Where the Apply checks out dataset-shared, beside the dataset's code.
SHARED_DIR = "shared"

#: The file tabledoc or fdl v2 reads the dataset's description from. Anything else may change the data.
DESCRIPTION_FILES = ("tabledoc.yml", "datapackage.json")
#: Markdown anywhere (the tables' guides, README.md, documents) and the tables' files
#: (<model>.tabledoc.yml, and *.fdl.yml of fdl v2).
DESCRIPTION_PATTERNS = ("*.md", "*.tabledoc.yml", "*.fdl.yml")
DESCRIPTION_DIR = "docs/"
#: The GitHub settings. A workflow also passes the build its inputs (secrets, mode,
#: the runner, the shared workflow it calls), so it keeps the data only when its jobs
#: changed nothing but the time limit. dataset-shared is not in the repository (the
#: Apply checks it out into shared/), so its changes do not show up here.
CI_DIR = ".github/"
WORKFLOWS_DIR = ".github/workflows/"
TIME_LIMITS = ("timeout_minutes", "timeout-minutes")
#: The schema that holds the description and the models' SQL in a version. tabledoc
#: load keeps the SQL from it alone, so a version that holds only the earlier _queria
#: or _meta schema is built.
DESCRIBED = "_tabledoc"


def is_description(path: str) -> bool:
    """Whether ``path`` (from the repository's root) only describes the dataset."""
    name = PurePosixPath(path).name
    return (
        path in DESCRIPTION_FILES
        or any(fnmatchcase(name, pattern) for pattern in DESCRIPTION_PATTERNS)
        or path.startswith(DESCRIPTION_DIR)
    )


def _without_time_limits(value):
    if isinstance(value, dict):
        return {k: _without_time_limits(v) for k, v in value.items() if k not in TIME_LIMITS}
    if isinstance(value, list):
        return [_without_time_limits(v) for v in value]
    return value


def _jobs(sha: str, path: str):
    """A workflow's jobs at ``sha``, without their time limits; None when it cannot be read."""
    import yaml

    shown = _git("show", f"{sha}:{path}")
    if shown.returncode:
        return None
    try:
        workflow = yaml.safe_load(shown.stdout)
    except yaml.YAMLError:
        return None
    return _without_time_limits(workflow.get("jobs")) if isinstance(workflow, dict) else None


def keeps_data(path: str, before: str, after: str) -> bool:
    """Whether the change to ``path`` between two commits leaves the data as it is.

    The description does, and .github/ does except a workflow whose jobs changed
    more than their time limit (when, not what, the build runs).
    """
    if is_description(path):
        return True
    if not path.startswith(CI_DIR):
        return False
    if not path.startswith(WORKFLOWS_DIR):
        return True
    jobs = _jobs(before, path)
    return jobs is not None and jobs == _jobs(after, path)


def built_from(message: str) -> str | None:
    """The commit a version's message records, if any."""
    found = _TRAILER.findall(message)
    return found[-1] if found else None


def shared_from(message: str) -> str | None:
    """The commit of dataset-shared a version's message records, if any."""
    found = _SHARED_TRAILER.findall(message)
    return found[-1] if found else None


def _git(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd)


def shared_commit() -> str | None:
    """The commit of dataset-shared a GitHub Actions run checked out into shared/."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return None
    head = _git("rev-parse", "HEAD", cwd=SHARED_DIR) if os.path.isdir(SHARED_DIR) else None
    sha = head.stdout.strip() if head is not None and head.returncode == 0 else ""
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None


def trailers(message: str) -> list[str]:
    """The Built-From and Shared-From lines a version's message records."""
    lines = []
    for name, pattern in ((TRAILER, _TRAILER), (SHARED_TRAILER, _SHARED_TRAILER)):
        found = pattern.findall(message)
        if found:
            lines.append(f"{name}: {found[-1]}")
    return lines


def checkout_commit() -> str | None:
    """The commit a GitHub Actions run checked out.

    Only a run records it: a build on someone's machine may hold changes that are
    not in any commit, so the next run builds again. The run itself changes
    uv.lock (it upgrades queria and fdl-cli), which is not the code it builds.
    """
    if not os.environ.get("GITHUB_ACTIONS"):
        return None
    # Not GITHUB_SHA, the commit that started the run: a manual or scheduled run checks
    # out the branch's head when its job starts (sync.yml).
    head = _git("rev-parse", "HEAD")
    sha = head.stdout.strip() if head.returncode == 0 else ""
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None


#: The folder the Apply's working_directory names (sync.yml). Unset, the paths stay as they are from
#: the repository's root, also for a build the Apply's directory runs in a folder: the repository's
#: root holds that dataset's dependencies (pyproject.toml, uv.lock) and may hold its code.
WORKING_DIRECTORY = "FDL_WORKING_DIRECTORY"


def dataset_prefix() -> str:
    """The dataset's folder from the repository's root, ending in / ("" when the Apply passes no working_directory)."""
    folder = os.environ.get(WORKING_DIRECTORY, "").strip().strip("/")
    return f"{PurePosixPath(folder).as_posix()}/" if folder else ""


def as_dataset_sees(paths: list[str], prefix: str) -> list[str]:
    """``paths`` (from the repository's root) as a dataset in the folder ``prefix`` sees them.

    A path in the folder is taken from the folder. The repository's .github/ stays as it is:
    its workflows run the build. Anything else in the repository (another dataset, an API's
    code) does not make this dataset's data and is left out, and so is a .github/ inside the
    folder, which GitHub does not run.
    """
    if not prefix:
        return list(paths)
    seen = []
    for path in paths:
        if path.startswith(prefix):
            inside = path[len(prefix):]
            if not inside.startswith(CI_DIR):
                seen.append(inside)
        elif path.startswith(CI_DIR):
            seen.append(path)
    return seen


def changed_since(sha: str) -> list[str] | None:
    """The paths that differ between ``sha`` and the checkout, or None when git cannot tell.

    Paths are from the dataset's folder (``as_dataset_sees``); the repository's .github/ from its root.
    """
    if _git("cat-file", "-e", f"{sha}^{{commit}}").returncode:
        # A shallow checkout (actions/checkout fetches one commit) lacks it.
        if _git("fetch", "--quiet", "--depth=1", "origin", sha).returncode:
            return None
    head = checkout_commit()
    if head is None:
        return None
    # -z: paths as they are (not quoted, as core.quotePath does to non-ASCII names).
    # --no-renames: a file moved keeps its old path in the list, so code moved under
    # docs/ is not taken for a description.
    diff = _git("diff", "--name-only", "--no-renames", "-z", sha, head)
    if diff.returncode:
        return None
    return as_dataset_sees([path for path in diff.stdout.split("\0") if path], dataset_prefix())


def only_description_since(message: str) -> str | None:
    """The commit the version with this message was built from, when only the description
    and .github/ changed since."""
    sha = built_from(message)
    changed = changed_since(sha) if sha else None
    checkout = checkout_commit()
    if not changed or checkout is None or not all(keeps_data(path, sha, checkout) for path in changed):
        return None
    return sha


def message_of(manifest: str) -> str:
    """The message of an FDL v2 commit, from its manifest. Empty when there is no such file."""
    try:
        return json.loads(Path(manifest).read_text()).get("fdl:message") or ""
    except FileNotFoundError:
        return ""


def description_only(store) -> str | None:
    """The commit apply was built from, when the checkout changed only the description and .github/ since.

    A version with no _tabledoc schema (one from before it, even with the earlier
    _queria or _meta) builds, as tabledoc load cannot keep its models' SQL. A push
    that changed nothing (an empty commit pushed to build again) builds as before.
    """
    from fdl import diff as diffs
    from fdl import repo

    head = repo.head(store, "refs/heads/apply")
    sha = head and only_description_since(head.message)
    if not sha:
        return None
    tables = (diffs.indexed(store, head) or {}).get("tables") or {}
    if not any(name.split(".", 1)[0] == DESCRIBED for name in tables):
        print("apply holds no _tabledoc schema, so its SQL cannot be kept: building", file=sys.stderr)
        return None
    return sha


def main(argv: list[str]) -> int:
    if argv[:1] == ["trailer"] and len(argv) == 1:
        sha = checkout_commit()
        if sha:
            print(f"{TRAILER}: {sha}")
            shared = shared_commit()
            if shared:
                print(f"{SHARED_TRAILER}: {shared}")
        return 0
    if argv[:1] == ["carry-v2"] and len(argv) == 2:
        print("\n".join(trailers(message_of(argv[1]))))
        return 0
    if argv[:1] == ["check-v2"] and len(argv) == 2:
        print(only_description_since(message_of(argv[1])) or "")
        return 0
    if argv[:1] == ["carry"] and len(argv) == 2:
        from fdl import repo
        from fdl.stores import open_store

        head = repo.head(open_store(argv[1]), "refs/heads/apply")
        for line in trailers(head.message) if head else []:
            print(line)
        return 0
    if argv[:1] == ["check"] and len(argv) == 2:
        from fdl.stores import open_store

        sha = description_only(open_store(argv[1]))
        if sha:
            print(sha)
        return 0
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
