#!/usr/bin/env bash
# Build a dataset described by datapackage.json and *.fdl.yml, and publish it as FDL v2 only.
# build-fdl.sh runs this when the dataset has no tabledoc.yml, with the same arguments and
# environment. README.md「v2 だけの公開」.
#
# The build writes to the working catalog FDL_WORKING and puts new data files into
# FDL_DATA_PATH, as with v1. build_v2.py makes the catalog from the latest version, and
# publishes what the build left. There are no branches: a version is published at once.
#
# Besides the environment of build-fdl.sh:
#   FDL_V2         the path of the fdl v2 binary
#   FDL_V2_STORE   a folder to publish to instead of Queria, to try a build
# Not used here: FDL_CHANGED_ONLY, FDL_PUSH_VERSION and FDL_UNDESCRIBED
# Use FDL_HIDE_UNDESCRIBED=1 to hide undescribed tables from listings.
#
# Exit code 75: a newer run builds this commit's successor, so nothing was built.
set -euo pipefail

SUPERSEDED=75
here="$(cd "$(dirname "$0")" && pwd)"
if [ -n "${FDL_PUSH_VERSION:-}" ]; then
    echo "push_version is for FDL v1: run the Apply again without it" >&2
    exit 2
fi
if [ -f v2/datapackage.json ]; then
    echo "fdl does not read v2/datapackage.json: move its entities and dependencies to datapackage.json" >&2
    exit 2
fi
name="$(python3 -c 'import json; print(json.load(open("datapackage.json"))["name"])')"
export FDL_REMOTE="${FDL_REMOTE:-https://data.queria.io/datasets/queria/$name/}"
# The wheel and its Python API must come from the same isolated environment.
if [[ -z "${FDL_V2:-}" || ! -x "$FDL_V2" || ! -f "$(dirname "$FDL_V2")/../pyvenv.cfg" ]]; then
    echo "Set FDL_V2 to bin/fdl in a virtual environment with fdl-cli 0.53.0 or later" >&2
    exit 2
fi
build_python="$(dirname "$FDL_V2")/python"
export FDL_NATIVE_BUILD=1
v2() { "$build_python" -Es "$here/build_v2.py" "$@"; }
shared() { uv run python "$here/$1" "${@:2}"; }

python3 "$here/check_models.py" models

# See build-fdl.sh.
stop_if_superseded() {
    local newer
    newer="$(uv run python "$(dirname "$0")/superseded.py")" || newer=
    if [[ "$newer" =~ ^[0-9a-f]{40}$ ]]; then
        echo "::notice::$GITHUB_REF moved on to $newer, whose run builds it: not $1"
        # With FDL_CHANGED_DIRECTORIES the answer is about this directory alone.
        if [ -n "${FDL_SUPERSEDED_MARKER:-}" ] && [ "${FDL_CHANGED_DIRECTORIES:-}" != 1 ]; then
            printf '%s\n' "$newer" > "$FDL_SUPERSEDED_MARKER"
        fi
        exit "$SUPERSEDED"
    fi
}

unset FDL_DBT_PREPARED FDL_DBT_PENDING
if [[ -n "${FDL_MIGRATED_ID:-}${FDL_MIGRATION_SHA256+x}" ]]; then
    if [[ -z "${FDL_V2_STORE:-}" || -z "${FDL_MIGRATED_ID:-}" || -n "${FDL_CREATE:-}" ||
          ( -n "${FDL_MIGRATION_SHA256+x}" && ! "$FDL_MIGRATION_SHA256" =~ ^[0-9a-f]{64}$ ) ]]; then
        echo "Expected local FDL_V2_STORE, FDL_MIGRATED_ID, optional SHA-256 and no FDL_CREATE" >&2
        exit 2
    fi
    "$FDL_V2" host migrate --help >/dev/null
    # Migration needs all tables, even when ordinary runs would skip dbt.
    unset FDL_DBT_STATE_DIR FDL_INPUT_KEY FDL_INPUT_STATE FDL_SELECT
fi
if [[ -n "${FDL_DBT_STATE_DIR:-}" && "${FDL_DBT_PREPARE:-}" == 1 && "$#" == 2 &&
      "$1" == python && "$2" == main.py ]]; then
    pending_dir="$(mktemp -d)"
    trap 'rm -rf "$pending_dir"' EXIT
    export FDL_DBT_PENDING="$pending_dir/inputs.json"
    uv run --frozen python -c 'from main import prepare_inputs, inputs; from shared.scripts.dbt_select import prepare; prepare_inputs(); prepare(inputs())'
    export FDL_DBT_PREPARED=1
    if [[ ! -f scripts/inputs.json ]] && "$build_python" -Es "$here/dbt_select.py" check; then
        echo "dbt and FDL skipped: inputs and published commit match"
        exit 0
    fi
fi
if ! "$build_python" -I -c 'from fdl.build import start, same_contents, freeze'; then
    echo "FDL_V2 requires fdl.build (fdl-cli 0.53.0 or later)" >&2
    exit 2
fi
detached="$("$build_python" -I -c 'from fdl import fetch; print(hasattr(fetch, "recovery_key"))')"
if [[ -z "${FDL_V2_STORE:-}" && "$detached" == True ]]; then
    echo "This CLI requires an isolated local FDL_V2_STORE. Remote publishing is disabled." >&2
    exit 2
fi
if [[ "${FDL_ICEBERG_INPUTS:-}" == all ]]; then
    if [[ "$detached" != True || ! -f scripts/inputs.json ]]; then
        echo "FDL_ICEBERG_INPUTS=all requires the new CLI and scripts/inputs.json" >&2
        exit 2
    fi
elif [[ "$detached" == True ]]; then
    export FDL_ICEBERG_INPUTS=1
else
    unset FDL_ICEBERG_INPUTS
fi
version="$("$FDL_V2" --version)"
stop_if_superseded building
rm -rf .fdl
if [[ -n "${FDL_DBT_PENDING:-}" ]]; then
    mkdir .fdl
    if [[ -f "$FDL_DBT_PENDING" ]]; then
        mv "$FDL_DBT_PENDING" .fdl/dbt-inputs.json
    fi
    unset FDL_DBT_PENDING
    rmdir "$pending_dir"
    trap - EXIT
fi
# New data files and the files that fdl commits. Kept if the build fails.
FDL_SOURCE="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/fdl-source.XXXXXX")"
export FDL_SOURCE
trap 'if [ "$?" = 0 ]; then rm -rf "$FDL_SOURCE"; else echo "the files of the failed build are in $FDL_SOURCE" >&2; fi' EXIT
if [ -n "${FDL_CREATE:-}" ] && [ -z "${FDL_V2_STORE:-}" ]; then
    python3 "$here/create_dataset.py" "$FDL_REMOTE" "$FDL_CREATE"
fi
FDL_AUTHOR="${FDL_AUTHOR:-$(git config user.name || echo build)}"
export FDL_AUTHOR
if [[ -f scripts/inputs.json ]]; then
    python3 -S "$here/pinned_inputs.py" prepare
fi
v2 start
if [[ -f .fdl/input-catalogs/selection.json ]]; then
    "$build_python" -Es "$here/pinned_inputs.py" materialize
    export UPSTREAM_CATALOGS="$PWD/.fdl/input-catalogs"
    export FDL_INPUT_MANIFESTS="$UPSTREAM_CATALOGS"
    if [[ -f "$UPSTREAM_CATALOGS/dbt/profiles.yml" ]]; then
        export DBT_PROFILES_DIR="$UPSTREAM_CATALOGS/dbt"
    fi
fi
export FDL_WORKING="$PWD/.fdl/work.sqlite"
export FDL_DATA_PATH="$FDL_SOURCE/tables/"
QUERIA_USER_AGENT="${QUERIA_USER_AGENT:-queria-build/fdl-${version#fdl }}"
export QUERIA_USER_AGENT
before="$(python3 "$here/check_shrink.py" snapshot)"
last="$(python3 "$here/check_shrink.py" copy)"

# fdl reads the path, SQL and dependencies of each table in dbt's manifest. A build that ran no
# dbt, because its source had nothing new, has none: dbt parse writes it, and build_v2.py takes
# the SQL from the latest version. After a build of only some models every model is compiled.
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
    # The manifest of an earlier run here is not of this build.
    rm -f target/manifest.json
    uv run "$@"
    if [ -f target/manifest.json ]; then
        shared drop_stale.py target/manifest.json "$name"
        shared check_names.py target/manifest.json "$name" ${NAMES_STRICT:+--strict}
    fi
    python3 "$here/check_shrink.py" check "$last"
    shared check_stats.py check "$last"
    complete_manifest
}

commit_message() {
    printf '%s\n\n%s' "${FDL_MESSAGE:-$1}" "$2"
}

# A push that changed only the description or .github/ since the last build publishes the
# new description on the data of the latest version (scripts/built_from.py).
if [ -z "${FDL_MIGRATED_ID:-}" ] && [ ! -f .fdl/input-catalogs/selection.json ] && [ -z "${FDL_DBT_PREPARED:-}" ] && [ "${GITHUB_EVENT_NAME:-}" = push ] && [ -n "$(shared built_from.py check-v2 .fdl/parent.json)" ]; then
    echo "only the description or .github/ changed since the last build: not running the build"
    rm -f target/manifest.json
    if { [ ! -f dbt_project.yml ] || { uv run dbt deps --quiet && uv run dbt parse --quiet; }; } &&
        v2 publish --meta-only -m "$(commit_message "Update the description" "$(shared built_from.py carry-v2 .fdl/parent.json)")"; then
        exit 0
    fi
    # Such as a description of a table that the latest version lacks.
    echo "the description could not be published on the data of the latest version: running the build" >&2
fi
build "$@"
v2 publish --since "$before" -m "$(commit_message build "$(shared built_from.py trailer)")"
if [[ -n "${FDL_MIGRATION_SHA256:-}" ]]; then
    trap - EXIT
    echo "FDL_SOURCE=$FDL_SOURCE"
    exit 0
fi
if [ -n "${FDL_DBT_STATE_DIR:-}" ]; then
    python3 "$here/dbt_select.py" || echo "::warning::could not cache dbt inputs"
fi
if [[ -n "${FDL_INPUT_KEY:-}" && -n "${FDL_INPUT_STATE:-}" ]]; then
    python3 -S "$here/declared_inputs.py" || echo "::warning::could not cache declared inputs"
fi
