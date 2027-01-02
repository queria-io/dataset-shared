#!/usr/bin/env bash
# Build a dataset with fdl: clone the apply branch, build on it, push a new
# version to it, and bring it into main. Called from each dataset's scripts/build.sh.
# `tabledoc load` checks the description and writes it into the catalog's _tabledoc schema
# between the build and the commit, so a failed check makes no version.
#
# Usage:
#   scripts/build.sh                  # build and publish
#   scripts/build.sh python other.py  # ... with a different build command
#
# The build reads and writes the working catalog fdl checks out: FDL_WORKING is
# its path and FDL_DATA_PATH the folder new data files go to (profiles.yml
# attaches both). tabledoc load writes the description from tabledoc.yml and the
# files beside it into its _tabledoc schema, fdl commit freezes it into a
# version, and fdl push uploads it to refs/heads/apply. Only fdl writes under .fdl/.
#
# refs/heads/apply holds only versions built from this code, and this code is where
# the description is changed. apply never takes main in, so a change made on main
# would conflict with every later build; errors in the data go to the publisher of
# the source data. When main holds nothing but what earlier builds brought, apply is
# merged into main here (scripts/sync_branch.py). When someone changed main since,
# the build stops with main left as it is, so nobody's change is merged unseen.
#
# Environment:
#   FDL_TOKEN    a Queria API token that may write the dataset (or `queria login`, which lets fdl ask queria for it).
#                Not used in a GitHub Actions job with `id-token: write` (see below)
#   FDL_REMOTE   the repository (default: https://data.queria.io/datasets/queria/<name>/)
#   FDL_MESSAGE  the version's message (default: build, or "Update the description" when the build is skipped)
#   FDL_AUTHOR   who made it (default: git's user.name)
#   FDL_ALLOW_EMPTY  1 to make a version even when the tables hold the same rows as the last one
#                (fdl commit --allow-empty). For a change that only rewrites the files, such as
#                the row group size or the compression (the Apply passes it with allow_empty)
#   FDL_ALLOW_SHRINK  the tables that may lose many of their rows or values in this build, as schema.table
#                separated by spaces, or * for every table (scripts/check_shrink.py, check_description.py)
#   FDL_ASSETS   a folder with the files the asset columns point at (linked into the folder fdl commit --assets takes).
#                Default: data/assets of the dataset's folder, when the build made it
#   FDL_CREATE   public or private: make the dataset on Queria with that visibility when it is not there yet
#                (scripts/create_dataset.py; the Apply passes it with create_dataset). Unset: a dataset
#                that is not there stops the build
#   FDL_UNDESCRIBED  hidden: tables with no description (no table file) are hidden from lists and search on Queria
#   FDL_CHANGED_DIRECTORIES  1 when the workflow builds, on a push, only the directories the push
#                changed: a newer run stops this one only if it changed this directory (superseded.py)
#   FDL_CHANGED_ONLY  1 to run, on a push to main, only the dbt models whose code changed since apply
#                was built and what reads them (scripts/changed_models.py; the Apply passes it with
#                changed_only). The build gets their names as FDL_SELECT (empty: every model) and
#                hands them to `dbt run --select`. For a dataset that pins the upstream datasets in its code
#   FDL_V2       the path of the fdl v2 binary: the version is also published as FDL v2. Outside GitHub
#                Actions, a dataset already published as v2 does not build without it
#   FDL_PUSH_VERSION  a version a build committed and uploaded whose push did not move apply (the
#                Apply passes it with push_version): move apply to it and bring it into main, without building
#   FDL_FREE_DISK  1 to remove tools the runner has and the build does not use, before
#                running the build (the Apply passes it with free_disk). Only in GitHub Actions;
#                not done when the build is skipped
#   QUERIA_USER_AGENT  the name the build reads data.queria.io under (default: queria-build/fdl-<version>)
set -euo pipefail

# An early successful exit (superseded or push_version) did not build this target.
if [ "${FDL_OBSERVE:-}" = 1 ]; then
    observe() {
        timeout 6s python3 "$(dirname "$0")/dataset_event.py" "$1" "$event_path" || echo "::warning::Dataset observation interrupted"
    }
    event_path=.
    if [ "$PWD" != "$GITHUB_WORKSPACE" ]; then
        event_path="${PWD#"$GITHUB_WORKSPACE"/}"
    fi
    observation=skipped
    trap 'if [ "$?" -eq 0 ]; then observe "$observation"; else observe failed; fi' EXIT
    observe started
fi

if [ "$#" -eq 0 ]; then
    set -- python main.py
fi

# Each directory runs in its own process. Never change another target's writer.
if [[ "${FDL_MIGRATION_MAP:-}" == 1 ]]; then
    registered="$(python3 -S "$(dirname "$0")/migrated_targets.py" select)"
    if [[ -n "$registered" ]]; then
        export FDL_MIGRATED_ID="$registered" FDL_V2="${FDL_MIGRATION_CLI:?Missing migrated writer}"
        unset FDL_CREATE
    fi
fi

# A dataset described by datapackage.json and *.fdl.yml is published as FDL v2 only.
if [ ! -f tabledoc.yml ] && [ -f datapackage.json ]; then
    status=0
    "$(dirname "$0")/build-v2.sh" "$@" || status=$?
    # 75: a newer run builds this branch, and nothing was built.
    if [ "$status" = 75 ]; then exit 0; fi
    observation=built
    exit "$status"
fi

if [[ -n "${FDL_MIGRATED_ID:-}${FDL_MIGRATION_SHA256:-}" ]]; then
    echo "Migration requires a native datapackage.json build without tabledoc.yml" >&2
    exit 2
fi

# Only v1 builds need the legacy Python CLI and tabledoc.
FDL_CLI_VERSION="$(python3 "$(dirname "$0")/fdl_versions.py" --build-cli)"
TABLEDOC_VERSION=0.26.0

# tabledoc.yml: the file tabledoc load reads the dataset from. A repository without it
# (one that still keeps queria.yml or dataset.yml) stops here instead of after the build.
described_by=tabledoc.yml
if [ ! -f "$described_by" ]; then
    echo "no tabledoc.yml: move the description in queria.yml or dataset.yml to tabledoc.yml" >&2
    exit 2
fi
name="$(sed -n 's/^name: *//p' "$described_by" 2>/dev/null | head -n 1 || true)"
if [ -z "$name" ]; then
    echo "$described_by has no name" >&2
    exit 2
fi
remote="${FDL_REMOTE:-https://data.queria.io/datasets/queria/$name/}"
work=".fdl/work.sqlite"

# Without FDL_V2, only v1 would become newer, and readers of v2 would keep the old data.
# In GitHub Actions the workflow decides it (scripts/fdl_versions.py).
if [ -z "${FDL_V2:-}" ] && [ "${GITHUB_ACTIONS:-}" != true ] &&
    curl -fsS -o /dev/null --retry 3 "${remote%/}/datapackage.json" 2>/dev/null; then
    echo "$remote is also published as FDL v2: set FDL_V2 to the path of the fdl v2 binary (README.md)" >&2
    exit 2
fi

# The models follow the layers and the idempotency rules (README.md), or nothing is built.
python3 "$(dirname "$0")/check_models.py" models

uv lock --quiet --upgrade-package "fdl-cli==$FDL_CLI_VERSION"

# In a GitHub Actions job that may ask for an OIDC token (`permissions: id-token:
# write`), fdl takes an hour's token from Queria whenever it
# needs one (scripts/queria_token.py), so FDL_TOKEN is not used. If Queria does not
# exchange, the build stops.
if [ -n "${ACTIONS_ID_TOKEN_REQUEST_URL:-}" ]; then
    export FDL_CONFIG="${RUNNER_TEMP:-$(mktemp -d)}/fdl-config.toml"
    helper="$(command -v python3) $(cd "$(dirname "$0")" && pwd)/queria_token.py"
    printf '[credential."%s"]\nhelper = "%s"\n' "$remote" "$helper" >"$FDL_CONFIG"
    unset FDL_TOKEN
fi

# The folder of the files fdl commit --assets uploads, made below. It is removed
# once fdl push has uploaded them: a push that fails reads it again when run again.
assets=

# What fdl status --json says of a working catalog: $2 of $1. fdl-cli before 0.35
# does not give remote, base and data_path there, so the build stops with that said.
fdl_status() {
    uv run fdl status "$1" --json | uv run python -c '
import json, sys

status = json.load(sys.stdin)
if sys.argv[1] not in status:
    sys.exit(f"fdl status --json gives no {sys.argv[1]}: the build needs fdl-cli 0.35 or later")
print(status[sys.argv[1]] or "")
' "$2"
}

# Where the build writes new data files (fdl status's data_path). Over HTTP clone
# keeps them in a local folder until commit uploads them; otherwise they go where
# the catalog says.
data_path() {
    fdl_status "$work" data_path
}

# fdl push, tried again when it fails. The files a try uploaded are not sent again (the
# host answers which it holds) and the profiles are kept beside the working catalog, so
# another try costs little more than moving the ref. When the host moved the ref but its
# answer was lost, the next try finds the ref there and only rewrites the refs list.
PUSH_TRIES=3
push_with_retry() {
    fdl_with_retry push "$1"
}

# An fdl command that ends by moving or creating a ref, tried up to PUSH_TRIES times.
fdl_with_retry() {
    local try
    for try in $(seq "$PUSH_TRIES"); do
        uv run fdl "$@" && return 0
        [ "$try" -lt "$PUSH_TRIES" ] || break
        echo "fdl $* failed (try $try of $PUSH_TRIES): trying again in $((try * 60)) s" >&2
        sleep $((try * 60))
    done
    return 1
}

# Bring apply into main, or stop. main is judged at the version its clone got,
# so a push to main in between is not merged unseen; a push after the clone
# makes the push below fail, which stops the build.
bring_into_main() {
    main=".fdl/main.sqlite"
    # The default branch, named to fdl clone and fdl branch: without it they take
    # refs/heads/main whatever HEAD names.
    default="$(uv run python "$(dirname "$0")/sync_branch.py" --default-branch "$remote")"
    decision="$(uv run python "$(dirname "$0")/sync_branch.py" "$remote")"
    if [ "$decision" != new ]; then
        uv run fdl clone "$remote" "$main" --branch "$default" >/dev/null
        base="$(fdl_status "$main" base)"
        decision="$(uv run python "$(dirname "$0")/sync_branch.py" "$remote" "$base")"
    fi
    diverged="fdl merge refs/heads/apply into a clone of main, then fdl push it"
    case "$decision" in
    new)
        # Creating main never moves a branch that is there: another try after main was
        # made at apply's version succeeds, and at any other version it stops.
        if ! fdl_with_retry branch "$remote" "${default#refs/heads/}" refs/heads/apply; then
            echo "::error::$default was not created at apply's version, so the dataset stays unpublished. Once $default is confirmed missing, fdl branch $remote ${default#refs/heads/} refs/heads/apply finishes it without building again." >&2
            exit 1
        fi
        ;;
    current)
        echo "main already holds what apply holds"
        ;;
    auto)
        if ! { uv run fdl merge refs/heads/apply "$main" --author "$author" -m "Merge apply" && uv run python "$(dirname "$0")/push_main.py" "$main" "$default"; }; then
            echo "could not confirm the merge of apply into main: check the remote head first ($diverged)" >&2
            exit 1
        fi
        ;;
    diverged)
        echo "main has changes of its own since the last build: main is left as it is ($diverged)" >&2
        exit 1
        ;;
    *)
        echo "sync_branch.py answered ${decision:-nothing}: main is left as it is" >&2
        exit 1
        ;;
    esac
    # With FDL_V2, the path of the fdl v2 binary, the version now on main is also
    # published as FDL v2. Only a successful promotion has a frozen catalog, and a
    # superseded run exits before this point. v1 stays published if this fails.
    if [ -n "${FDL_V2:-}" ]; then
        local catalog="$main" version
        if [ "$decision" = new ]; then catalog="$work"; fi
        version="$(fdl_status "$catalog" base)"
        [[ "$version" =~ ^[0-9a-f-]{36}$ ]] || return 1
        uv run --no-project --python 3.13 --script "$(dirname "$0")/publish_v2.py" "${remote%/}/" "$version" "$FDL_V2"
    fi
}

# A push run whose branch a newer run of this workflow builds (the head moved on and
# the new head has a run waiting, running or done) stops without building.
# Scheduled and manual runs always build.
# The Apply does not cancel the run in progress, as cutting a push short leaves the
# catalog half matched to its files; the runs that wait meanwhile stop here instead.
# Asked once, before building (scripts/superseded.py). A run that has built pushes what it
# built even when the branch moved on meanwhile: a long build is not thrown away, and the
# newer run builds on top of it.
stop_if_superseded() {
    local newer
    newer="$(uv run python "$(dirname "$0")/superseded.py")" || newer=
    if [[ "$newer" =~ ^[0-9a-f]{40}$ ]]; then
        echo "::notice::$GITHUB_REF moved on to $newer, whose run builds it: not $1"
        # With FDL_CHANGED_DIRECTORIES the answer is about this directory alone.
        if [ -n "${FDL_SUPERSEDED_MARKER:-}" ] && [ "${FDL_CHANGED_DIRECTORIES:-}" != 1 ]; then
            printf '%s\n' "$newer" > "$FDL_SUPERSEDED_MARKER"
        fi
        exit 0
    fi
}
stop_if_superseded building

# Every build starts from the last build, on the apply branch. Before the first,
# the branch starts where main is. "main" in this script is the dataset's default
# branch, the branch HEAD names (refs/heads/main unless it was changed).
rm -rf .fdl
if [ -n "${FDL_CREATE:-}" ]; then
    python3 "$(dirname "$0")/create_dataset.py" "$remote" "$FDL_CREATE"
fi
# Assigned first, so that set -e stops the build when the decision cannot be
# read: cloning an apply branch that was never started would build from nothing.
decision="$(uv run python "$(dirname "$0")/sync_branch.py" "$remote")"
if [ "$decision" = start ]; then
    uv run fdl branch "$remote" apply HEAD >/dev/null
fi
uv run fdl clone "$remote" "$work" --branch apply
FDL_DATA_PATH="$(data_path)"
export FDL_WORKING="$PWD/$work"
export FDL_DATA_PATH
# The repository the working catalog came from: fdl_read.py sends the token to it.
export FDL_REMOTE="$remote"
# Reads of other public datasets go by this name (profiles.yml's custom_user_agent),
# so data.queria.io does not count the build among its users.
QUERIA_USER_AGENT="${QUERIA_USER_AGENT:-queria-build/fdl-$(uv run python -c 'import importlib.metadata as m; print(m.version("fdl-cli"))')}"
export QUERIA_USER_AGENT

author="${FDL_AUTHOR:-$(git config user.name || echo build)}"
# ingest.py saves the units it fetched as versions on apply during a long build.
export FDL_AUTHOR="$author"

# The Apply run by hand with push_version: the version a build committed and uploaded but
# whose push did not move apply goes to apply as it is, and then into main. Nothing is
# built, so the hours of the build are not spent again. scripts/push_version.py checks
# that the version was committed on apply's head, so moving apply loses nothing.
if [ -n "${FDL_PUSH_VERSION:-}" ]; then
    case "$(uv run python "$(dirname "$0")/push_version.py" "$remote" "$FDL_PUSH_VERSION")" in
    forward)
        uv run fdl merge "$FDL_PUSH_VERSION" "$work"
        push_with_retry "$work"
        ;;
    current)
        echo "apply already holds $FDL_PUSH_VERSION"
        ;;
    *)
        exit 1
        ;;
    esac
    bring_into_main
    exit 0
fi

# A copy of the catalog as the last version left it, to compare the new one with
# (check_shrink.py, check_stats.py, check_description.py).
last="$(python3 "$(dirname "$0")/check_shrink.py" copy)"
last_built="$(uv run python "$(dirname "$0")/built_from.py" carry "$remote" | sed -n 's/^Built-From: //p')" || last_built=

# A push to main that changed only the description and .github/ (a workflow only in
# its time limit) since apply's last build makes a version of the new description on
# the data apply holds, without running the dataset's code: the data would come out the same (scripts/built_from.py).
# With the description unchanged too, fdl commit makes no version. Each version
# records the commit whose code made its data as a trailer of its message. The
# SQL and dependencies of the models come from the _tabledoc schema apply holds, so a
# version without it (one from before it, with the earlier _queria or _meta schema) is built.
built=
if [ "${GITHUB_EVENT_NAME:-}" = push ]; then
    built="$(uv run python "$(dirname "$0")/built_from.py" check "$remote")" || built=
    # Anything but a commit (a stray line on stdout) builds.
    [[ "$built" =~ ^[0-9a-f]{40}$ ]] || built=
fi

# FDL_CHANGED_ONLY: on a push that changed more than the description, the models to run
# (scripts/changed_models.py): nothing printed builds every model, "none" runs no model.
selected=
if [ -z "$built" ] && [ "${FDL_CHANGED_ONLY:-}" = 1 ] && [ "${GITHUB_EVENT_NAME:-}" = push ]; then
    selected="$(uv run python "$(dirname "$0")/changed_models.py" "$remote" "$name")" || selected=
    [[ "$selected" =~ ^[A-Za-z0-9_\ ]*$ ]] || selected=
fi

# tabledoc finds the table of each <model>.tabledoc.yml, and the SQL and dependencies of the
# models, in dbt's manifest. A build that ran no dbt, because its source had nothing new, has
# none: dbt parse writes it, and the SQL stays as apply's _tabledoc holds it. After a build of
# only some models the SQL of the others would be lost, so every model is compiled.
complete_manifest() {
    [ -f dbt_project.yml ] || return 0
    if [ ! -f target/manifest.json ]; then
        # Without it the version would lose the description of every table.
        uv run dbt deps --quiet
        uv run dbt parse --quiet
        return 0
    fi
    if uv run python - target/manifest.json <<'PY'
import json
import sys

nodes = json.load(open(sys.argv[1])).get("nodes", {}).values()
sys.exit(any(
    node.get("resource_type") == "model"
    and node.get("config", {}).get("materialized") != "ephemeral"
    and not node.get("compiled_code")
    for node in nodes
))
PY
    then
        return 0
    fi
    # dbt compile writes these too: they stay the build's (checks.py reads the results), or
    # its manifest when dbt cannot compile. The data is built, so that only loses some SQL.
    local kept
    kept="$(mktemp -d)"
    cp target/manifest.json "$kept/"
    [ ! -f target/run_results.json ] || cp target/run_results.json "$kept/"
    if ! uv run dbt compile --quiet; then
        echo "::warning::dbt could not compile every model: the description lacks the SQL of some tables"
        cp "$kept/manifest.json" target/
    fi
    [ ! -f "$kept/run_results.json" ] || cp "$kept/run_results.json" target/
    rm -rf "$kept"
}

build() {
    # Only on a GitHub Actions runner: on any other machine these are someone's tools.
    if [ "${FDL_FREE_DISK:-}" = 1 ] && [ "${GITHUB_ACTIONS:-}" = true ]; then
        df -h /
        sudo rm -rf /usr/share/dotnet /usr/local/lib/android /opt/ghc /usr/local/.ghcup /opt/hostedtoolcache/CodeQL
        df -h /
    fi
    # 前に手元で回した dbt の manifest を読まないように、ビルドの前に消す
    rm -f target/manifest.json
    if [ -n "$selected" ] && [ "$selected" != none ]; then
        echo "running only these dbt models: $selected"
        FDL_SELECT="$selected" uv run "$@"
    else
        uv run "$@"
    fi
    # Each build starts from the last version: drop what no dbt model makes any more
    # (a model removed, renamed or made ephemeral), or it stays in every later version.
    if [ -f target/manifest.json ]; then
        uv run python "$(dirname "$0")/drop_stale.py" target/manifest.json "$name"
        # Names that break README.md「名前」 are printed; NAMES_STRICT=1 stops the build on them.
        uv run python "$(dirname "$0")/check_names.py" target/manifest.json "$name" ${NAMES_STRICT:+--strict}
    fi
    # A table that lost many of its rows or values since the last version stops the build
    # before fdl commit: FDL_ALLOW_SHRINK names the tables that may (README.md「行や値が大きく減ったとき」).
    python3 "$(dirname "$0")/check_shrink.py" check "$last"
    # A file whose smallest or largest value the catalog holds wrongly makes queries lose rows, so it
    # stops the build before fdl commit (README.md「統計が実際の値と違うとき」).
    uv run python "$(dirname "$0")/check_stats.py" check "$last"
    complete_manifest
    trailer="$(uv run python "$(dirname "$0")/built_from.py" trailer)"
}

# Not running the build: only the description changed ($built), or no model did ("none").
skipped=
if [ -n "$built" ]; then
    echo "only the description or .github/ changed since the build from $built: not running the build"
    skipped=1
elif [ "$selected" = none ]; then
    echo "no dbt model changed since apply was built: not running the build"
    skipped=1
fi
if [ -n "$skipped" ]; then
    rm -f target/manifest.json
    # tabledoc finds the table of each <model>.tabledoc.yml in dbt's manifest. dbt parse
    # writes it without running a model (no compiled SQL: that stays as apply's _tabledoc holds it).
    # When dbt cannot parse the project here, the build runs instead.
    if [ -f dbt_project.yml ] && ! { uv run dbt deps --quiet && uv run dbt parse --quiet; }; then
        echo "dbt could not parse the project: running the build" >&2
        built= selected= skipped=
    fi
fi
if [ -n "$built" ]; then
    # The data is apply's: the version records the commits apply's head was built from.
    trailer="$(uv run python "$(dirname "$0")/built_from.py" carry "$remote")"
    [ -n "$trailer" ] || trailer="Built-From: $built"
elif [ -n "$skipped" ]; then
    # The data is what this code makes, as no model it runs changed.
    trailer="$(uv run python "$(dirname "$0")/built_from.py" trailer)"
else
    build "$@"
fi

# tabledoc checks the description and writes it as the _tabledoc tables of the working
# catalog: the dataset, its tables and columns, and the files (README.md, the
# tables' guides and the documents). It declares with fdl table and fdl dependency what fdl reads:
# the primary keys, the asset columns, the other datasets the views read
# (catalogs in profiles.yml), and no profile for its own tables and the tables
# Queria does not list, so it runs where this project's fdl is on PATH (uv run).
# It reads the rows it keeps from apply's files with FDL_TOKEN, which in GitHub
# Actions is the exchanged token (scripts/queria_token.py) and elsewhere FDL_TOKEN
# or QUERIA_TOKEN, else the token fdl reads the remote with (its helper after `queria login`).
# Into a folder outside .fdl/ it puts the files fdl commit --assets uploads:
# those documents, and the files of FDL_ASSETS linked in. From dbt's
# target/manifest.json it adds each model's SQL and dependencies; when the build
# was skipped, they stay as apply's _tabledoc holds them. The dataset's own
# environment may not hold tabledoc, so it runs as a tool, at TABLEDOC_VERSION.
# --isolated: uvx otherwise runs a tabledoc installed with `uv tool install` whenever
# it meets the bound, however old (uvx ignores --upgrade-package for it).
# --refresh-package: uvx otherwise resolves against the index it cached.
tabledoc=(uvx --isolated --refresh-package tabledoc --from "tabledoc==$TABLEDOC_VERSION" tabledoc)
assets="$(mktemp -d)"
published_manifest="$(mktemp -d)/manifest.json"
load=(--quiet --profiles "${DBT_PROFILES_DIR:-.}/profiles.yml" --out "$assets")
[ "${FDL_UNDESCRIBED:-}" = hidden ] && load+=(--hide-undescribed)
[ -z "${FDL_ASSETS:-}" ] && [ -d data/assets ] && FDL_ASSETS="$PWD/data/assets"
[ -n "${FDL_ASSETS:-}" ] && load+=(--assets "$FDL_ASSETS")
fdl_token() {
    uv run python "$(dirname "$0")/queria_token.py" 2>/dev/null && return 0
    # Otherwise the token fdl itself reads the remote with: its credential helper
    # (`queria login` on this machine) answers when FDL_TOKEN is not set.
    uv run python - "$remote" <<'PY'
import sys

from fdl.stores import credentials_for

token = credentials_for(sys.argv[1])
if not token:
    sys.exit(1)
print(token)
PY
}
run_load() {
    local token
    local load=("${load[@]}")
    # The models written outside the dataset's catalog (config(database='scratch')) are not its tables.
    if [ -f target/manifest.json ]; then
        python3 "$(dirname "$0")/published_manifest.py" target/manifest.json "$name" "$published_manifest"
        load+=(--manifest "$published_manifest")
    fi
    if token="$(fdl_token)"; then
        FDL_TOKEN="$token" uv run "${tabledoc[@]}" load "${load[@]}"
    else
        uv run "${tabledoc[@]}" load "${load[@]}"
    fi
}
status=0
run_load || status=$?
# When the build was skipped, a failed load runs the build and loads again: apply's
# _tabledoc may be unreadable here (2), or the tables dbt parse names may differ from
# the ones apply holds (1, such as a schema macro changed in dataset-shared, which
# built_from.py does not see). An error of the description itself fails again after the build.
if [ "$status" != 0 ] && [ -n "$skipped" ]; then
    echo "tabledoc load failed on the data apply holds: running the build" >&2
    built= selected= skipped=
    build "$@"
    status=0
    run_load || status=$?
fi
[ "$status" = 0 ] || exit "$status"
# A version that would lose the descriptions or the SQL of its tables stops here, before fdl commit.
uv run python "$(dirname "$0")/check_description.py" "$last" "$last_built"
# The tables the pipelines keep for themselves (_source and the like) stay out of Queria's lists.
uv run python "$(dirname "$0")/hide_internal.py" "$work"
# The description of earlier versions, in the _meta or _queria schema, is replaced by _tabledoc.
uv run python - "$work" <<'PY'
import sys

import duckdb

con = duckdb.connect()
con.execute("INSTALL ducklake; LOAD ducklake; INSTALL sqlite; LOAD sqlite;")
con.execute(f"ATTACH 'ducklake:{sys.argv[1]}' AS lake (META_TYPE 'sqlite', DATA_INLINING_ROW_LIMIT 0)")
for schema in ("_meta", "_queria"):
    if con.execute(
        "SELECT 1 FROM duckdb_schemas() WHERE database_name = 'lake' AND schema_name = ?", [schema]
    ).fetchone():
        con.execute(f"DROP SCHEMA lake.{schema} CASCADE")
        print(f"dropped the {schema} schema of earlier versions")
PY


message="${FDL_MESSAGE:-$([ -n "$built" ] && echo "Update the description" || echo build)}"
commit=(uv run fdl commit "$work" -m "$message${trailer:+$'\n\n'$trailer}" --author "$author" --assets "$assets")
[ "${FDL_ALLOW_EMPTY:-}" = 1 ] && commit+=(--allow-empty)
"${commit[@]}"
if ! push_with_retry "$work"; then
    pending="$(fdl_status "$work" pending)" || pending=
    echo "::error::fdl push failed $PUSH_TRIES times: apply is left as it was.${pending:+ To move apply to the version $pending without building again, run the Apply by hand with push_version $pending (it stops if the push did not upload the version).}"
    exit 1
fi
rm -rf "$assets"
bring_into_main
if [ -z "$skipped" ]; then
    observation=built
fi
