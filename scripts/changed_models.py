"""The dbt models a build has to run: those whose code changed since apply was built, and what reads them.

README.md「変えた表だけ作り直す」. Every build starts from the version apply holds, so a
model whose code did not change keeps its table as it is: the version keeps its data
files, and the push uploads and the host checks only the files of the tables the build
wrote. Run with FDL_CHANGED_ONLY=1 on a push to main; build-fdl.sh passes the answer
to the build as FDL_SELECT, which the dataset's build hands to `dbt run --select`.

Usage: python changed_models.py <remote> <catalog name>

Prints one of:
  (nothing)    build every model. Why goes to stderr
  none         no model changed: nothing to run
  <names>      the models to run, separated by spaces

It answers "every model" unless all of these hold, as the data could then differ from
what the code apply was built from makes:
- the repository is a dbt project, and apply's head records the commit it was built from
  (Built-From) and the commit of dataset-shared it was built with (Shared-From)
- since then the repository changed only the dbt project (dbt_project.yml and the model,
  macro, seed, snapshot, test and analysis folders), what built_from.py leaves out
  (the description, .github/ but a workflow's jobs) and the paths the calling workflow's
  push trigger ignores (paths-ignore: the repository says they do not make the data).
  A change anywhere else (main.py,
  profiles.yml, uv.lock, a script that pins the upstream datasets) builds every model
- dataset-shared's macros/ is the same as at Shared-From

The models are dbt's `state:modified+`, compared with the project as it was at
Built-From (parsed in a git worktree). A model whose table the working catalog lacks
runs too, with the models it reads that lack theirs: a model can drop a table it reads
after it is built (a post-hook), and the next build that runs only the model finds no table.
The upstream datasets must be pinned in the repository: a build of only the changed
models keeps the tables of the others as they were built from the upstream of that time.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

import built_from  # noqa: E402

#: The folders dbt reads the project from when dbt_project.yml names none.
DBT_PATHS = {
    "model-paths": ["models"],
    "macro-paths": ["macros"],
    "seed-paths": ["seeds"],
    "snapshot-paths": ["snapshots"],
    "test-paths": ["tests"],
    "analysis-paths": ["analyses"],
}
#: dataset-shared's folder whose changes reach the models (the macros dbt_project.yml names).
SHARED_MACROS = "macros"
NOT_TABLES = ("ephemeral",)


def project_folders(project: dict) -> list[str]:
    """The folders of the repository that hold the dbt project's code, ending in /."""
    folders = []
    for key, default in DBT_PATHS.items():
        for folder in project.get(key) or default:
            path = PurePosixPath(folder)
            # shared/macros is dataset-shared, not this repository (Shared-From covers it).
            if path.parts and path.parts[0] not in ("shared", "..") and not path.is_absolute():
                folders.append(path.as_posix().rstrip("/") + "/")
    return folders


def ignores(pattern: str, path: str) -> bool:
    """Whether a paths-ignore pattern of a GitHub workflow takes ``path``.

    `**` takes any part of a path and `*` any part of one name, as GitHub reads them.
    Negated patterns (`!...`) take nothing: the path is then counted as code.
    """
    if pattern.startswith("!"):
        return False
    parts = re.split(r"(\*\*/?|\*|\?)", pattern)
    regex = "".join(
        ".*" if part.startswith("**") else "[^/]*" if part == "*" else "[^/]" if part == "?" else re.escape(part)
        for part in parts
    )
    return re.fullmatch(regex, path) is not None


def workflow_ignores() -> list[str]:
    """The paths the push trigger of the workflow that started this run (GITHUB_WORKFLOW_REF) leaves out.

    Those are its paths-ignore, or the negated patterns of its paths (`!worker/**`).
    """
    import yaml

    path = workflow_file()
    if not path:
        return []
    # The path is from the repository's root; the build runs in the dataset's folder.
    top = _git("rev-parse", "--show-toplevel")
    root = Path(top.stdout.strip()) if top.returncode == 0 else Path(".")
    try:
        workflow = yaml.safe_load((root / path).read_text()) or {}
    except (OSError, yaml.YAMLError):
        return []
    # PyYAML reads the key `on` as True.
    trigger = workflow.get("on", workflow.get(True)) if isinstance(workflow, dict) else None
    push = trigger.get("push") if isinstance(trigger, dict) else None
    if not isinstance(push, dict):
        return []
    ignored = push.get("paths-ignore")
    if isinstance(ignored, list):
        return [p for p in ignored if isinstance(p, str)]
    paths = push.get("paths")
    if isinstance(paths, list):
        return [p[1:] for p in paths if isinstance(p, str) and p.startswith("!")]
    return []


def workflow_file() -> str:
    """The workflow file (from the repository's root) that started this run, or "" outside GitHub Actions."""
    ref = os.environ.get("GITHUB_WORKFLOW_REF", "") if os.environ.get("GITHUB_ACTIONS") else ""
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not ref.startswith(repository + "/") or "@" not in ref:
        return ""
    return ref[len(repository) + 1:].rsplit("@", 1)[0]


def only_project(
    changed: list[str],
    folders: list[str],
    before: str,
    after: str,
    ignored: list[str] = (),
    prefix: str = "",
    workflow: str = "",
) -> str | None:
    """None when every path in ``changed`` is the dbt project's code or keeps the data, else the first that is not.

    ``changed`` is as the dataset in the folder ``prefix`` sees it (built_from.changed_since).
    paths-ignore patterns are from the repository's root.
    In a repository with a dataset in a folder, the other workflows of the repository (``workflow`` is
    the one running) do not run this build, so their changes leave the data as it is.
    """
    for path in changed:
        if path == "dbt_project.yml" or any(path.startswith(folder) for folder in folders):
            continue
        if prefix and workflow and path.startswith(built_from.WORKFLOWS_DIR) and path != workflow:
            continue
        from_root = path if path.startswith(built_from.CI_DIR) else prefix + path
        if any(ignores(pattern, from_root) for pattern in ignored):
            continue
        if built_from.keeps_data(path, before, after):
            continue
        return path
    return None


def with_missing(selected: set[str], nodes: dict, existing: set[tuple[str, str]], catalog: str) -> set[str]:
    """``selected``, with each model they read (through ephemeral ones) whose table the catalog lacks.

    A model added that way runs, so the models it reads are looked at too.
    """
    def relation(node):
        return (node["schema"].lower(), (node.get("alias") or node["name"]).lower())

    def missing(node):
        return (
            node.get("database") == catalog
            and node.get("config", {}).get("materialized") not in NOT_TABLES
            and relation(node) not in existing
        )

    wanted = set(selected)
    pending = [*selected]
    seen = set()
    while pending:
        uid = pending.pop()
        if uid in seen:
            continue
        seen.add(uid)
        for parent in nodes.get(uid, {}).get("depends_on", {}).get("nodes", []):
            node = nodes.get(parent)
            if node is None or node.get("resource_type") != "model":
                continue
            ephemeral = node.get("config", {}).get("materialized") in NOT_TABLES
            if parent not in wanted and missing(node):
                wanted.add(parent)
                pending.append(parent)
            elif ephemeral:
                # An ephemeral model has no table: look through it at what it reads.
                pending.append(parent)
    # Ephemeral models run inside the models that read them: naming them changes nothing.
    return {uid for uid in wanted if nodes.get(uid, {}).get("config", {}).get("materialized") not in NOT_TABLES}


def _git(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd)


def shared_macros_same(sha: str, shared: Path) -> bool:
    """Whether dataset-shared's macros/ is the same at ``sha`` as in the checkout ``shared``."""
    if not (shared / ".git").exists():  # a folder, or a file in a worktree
        return False
    if _git("cat-file", "-e", f"{sha}^{{commit}}", cwd=str(shared)).returncode:
        if _git("fetch", "--quiet", "--depth=1", "origin", sha, cwd=str(shared)).returncode:
            return False
    return _git("diff", "--quiet", sha, "HEAD", "--", SHARED_MACROS, cwd=str(shared)).returncode == 0


def _dbt(*args: str, cwd: str) -> str:
    """Run dbt; its stdout."""
    dbt = shutil.which("dbt")
    if dbt is None:
        raise RuntimeError("dbt is not on PATH")
    done = subprocess.run([dbt, *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"dbt {args[0]} failed in {cwd}:\n{done.stdout[-2000:]}{done.stderr[-2000:]}")
    return done.stdout


def previous_state(sha: str, into: Path, profiles_dir: str, prefix: str = "") -> Path:
    """The manifest of the project at ``sha``: its target folder, for `--state`.

    ``prefix`` is the dataset's folder from the repository's root (built_from.dataset_prefix).
    """
    worktree = into / "previous"
    if _git("worktree", "add", "--quiet", "--detach", str(worktree), sha).returncode:
        raise RuntimeError(f"git could not check out {sha}")
    tree = worktree / prefix if prefix else worktree
    if Path("shared").exists():
        link = tree / "shared"
        # A commit from when dataset-shared was a submodule checks it out as an empty folder.
        if link.is_dir() and not link.is_symlink() and not any(link.iterdir()):
            link.rmdir()
        if not link.exists():
            link.symlink_to(Path("shared").resolve())
    target = into / "previous-target"
    try:
        if (tree / "packages.yml").exists() or (tree / "dependencies.yml").exists():
            _dbt("deps", "--quiet", cwd=str(tree))
        _dbt("parse", "--quiet", "--profiles-dir", profiles_dir, "--target-path", str(target), cwd=str(tree))
    finally:
        _git("worktree", "remove", "--force", str(worktree))
    return target


def modified(state: Path, into: Path, profiles_dir: str) -> tuple[set[str], dict]:
    """The unique ids of `state:modified+` models, and the nodes of the project as it is."""
    target = into / "target"
    # --quiet keeps dbt's log off stdout, but not what ls lists.
    listed = _dbt(
        "ls", "--quiet", "--resource-type", "model", "--select", "state:modified+",
        "--state", str(state), "--output", "json", "--output-keys", "unique_id",
        "--profiles-dir", profiles_dir, "--target-path", str(target), "--log-path", str(into / "logs"),
        cwd=".",
    )
    ids = {json.loads(line)["unique_id"] for line in listed.splitlines() if line.strip().startswith("{")}
    manifest = json.loads((target / "manifest.json").read_text())
    return ids, manifest.get("nodes", {})


def existing_relations(catalog: str) -> set[tuple[str, str]]:
    """(schema, name) of the tables and views in the working catalog, lower case."""
    import duckdb

    from drop_stale import literal, quote

    con = duckdb.connect()
    con.execute("INSTALL ducklake; LOAD ducklake")
    con.execute(
        f"ATTACH {literal('ducklake:' + os.environ['FDL_WORKING'])} AS {quote(catalog)} "
        f"(DATA_PATH {literal(os.environ['FDL_DATA_PATH'])}, OVERRIDE_DATA_PATH true, META_TYPE 'sqlite', READ_ONLY)"
    )
    rows = con.execute(
        "SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = ? "
        "UNION ALL SELECT schema_name, view_name FROM duckdb_views() WHERE database_name = ? AND NOT internal",
        [catalog, catalog],
    ).fetchall()
    return {(schema.lower(), name.lower()) for schema, name in rows}


def select(store, catalog: str) -> tuple[str | None, str]:
    """(what to print, why). None builds every model."""
    import yaml
    from fdl import repo

    if not Path("dbt_project.yml").exists():
        return None, "not a dbt project"
    head = repo.head(store, "refs/heads/apply")
    if head is None:
        return None, "apply holds no version yet"
    sha = built_from.built_from(head.message)
    shared_sha = built_from.shared_from(head.message)
    if not sha or not shared_sha:
        return None, "apply's head does not record the commits it was built from"
    checkout = built_from.checkout_commit()
    changed = built_from.changed_since(sha)
    prefix = built_from.dataset_prefix()
    if checkout is None or changed is None:
        return None, f"git cannot tell what changed since {sha}"
    project = yaml.safe_load(Path("dbt_project.yml").read_text()) or {}
    other = only_project(changed, project_folders(project), sha, checkout, workflow_ignores(), prefix, workflow_file())
    if other is not None:
        return None, f"{other} changed since {sha[:7]}, and it is not the dbt project's models"
    if not shared_macros_same(shared_sha, Path("shared")):
        return None, f"dataset-shared's macros changed since {shared_sha[:7]}"
    profiles_dir = os.environ.get("DBT_PROFILES_DIR") or "."
    with tempfile.TemporaryDirectory() as work:
        state = previous_state(sha, Path(work), profiles_dir, prefix)
        ids, nodes = modified(state, Path(work), profiles_dir)
    root = project.get("name")
    ids = {uid for uid in ids if nodes.get(uid, {}).get("package_name") == root}
    wanted = with_missing(ids, nodes, existing_relations(catalog), catalog) if ids else set()
    if not wanted:
        return "none", f"no model changed since {sha[:7]}"
    names = sorted(nodes[uid]["name"] for uid in wanted)
    return " ".join(names), f"{len(names)} model(s) changed since {sha[:7]} or lack their table: " + ", ".join(names)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.split("\n\n")[2], file=sys.stderr)
        return 2
    from fdl.stores import open_store

    try:
        answer, why = select(open_store(argv[0]), argv[1])
    except Exception as exc:  # noqa: BLE001 - any doubt builds every model
        answer, why = None, f"could not tell which models changed ({exc})"
    print(f"changed_models: {why}" + ("" if answer is not None else ": building every model"), file=sys.stderr)
    if answer:
        print(answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
