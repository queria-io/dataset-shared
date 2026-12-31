#!/usr/bin/env bash
# Install the release selected by fdl_versions.py without changing the build CLI.
set -euo pipefail
dir="$RUNNER_TEMP/fdl-v2"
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
  uv venv --python 3.13 "$dir/venv"
  uv pip install --python "$dir/venv/bin/python" "$dir/$name" 'duckdb==2.0.1'
  cli="$dir/venv/bin/fdl"
  test "$("$cli" --version)" = "fdl $FDL_VERSION"
else
  tar -xzf "$dir/$name" -C "$dir" fdl
  cli="$dir/fdl"
  "$cli" --version
fi
echo "path=$cli" >> "$GITHUB_OUTPUT"
