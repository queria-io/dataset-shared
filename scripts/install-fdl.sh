#!/usr/bin/env bash
# Install the release selected by fdl_versions.py without changing the build CLI.
set -euo pipefail
dir="$RUNNER_TEMP/fdl-v2"
if [[ "${FDL_MIGRATION_INSTALL:-}" == 1 ]]; then dir="$RUNNER_TEMP/fdl-migrated"; fi
mkdir "$dir"
case "${FDL_ARTIFACT:-tar}" in
  tar) name=fdl-x86_64-unknown-linux-gnu.tar.gz ;;
  wheel) name="fdl_cli-${FDL_VERSION}-py3-none-any.whl" ;;
  *) echo "Unknown FDL artifact" >&2; exit 1 ;;
esac
curl -fsSL --retry 5 -o "$dir/$name" \
  "https://github.com/queria-io/fdl/releases/download/cli-v$FDL_VERSION/$name"
echo "$FDL_SHA256  $dir/$name" | sha256sum -c -
if [[ "$name" == *.whl ]]; then
  uv venv --no-config --python 3.13 "$dir/venv"
  # The dependencies are those in the uv.lock of the release, checked by hash.
  uv pip install --no-config --python "$dir/venv/bin/python" --only-binary :all: --require-hashes \
    -r "$(dirname "$0")/fdl-requirements.txt"
  uv pip install --no-config --python "$dir/venv/bin/python" --no-deps "$dir/$name"
  cli="$dir/venv/bin/fdl"
  if [[ "${FDL_DBT_SELECTIVE:-}" == true ]]; then
    test -x "$cli"
    test "$("$dir/venv/bin/python" -I -c 'from importlib.metadata import version; print(version("fdl-cli"))')" = "$FDL_VERSION"
    echo "Verified fdl-cli $FDL_VERSION from package metadata"
  else
    test "$("$cli" --version)" = "fdl $FDL_VERSION"
  fi
else
  tar -xzf "$dir/$name" -C "$dir" fdl
  cli="$dir/fdl"
  "$cli" --version
fi
echo "path=$cli" >> "$GITHUB_OUTPUT"
