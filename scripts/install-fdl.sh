#!/usr/bin/env bash
# fdl_versions.py resolves the release, asset type and SHA-256 together.
set -euo pipefail
dir="$RUNNER_TEMP/fdl-v2"
mkdir "$dir"
case "${FDL_ARTIFACT:-binary}" in
  binary) asset=fdl-x86_64-unknown-linux-gnu.tar.gz ;;
  wheel) asset="fdl_cli-${FDL_VERSION}-py3-none-any.whl" ;;
  *) echo "Unknown FDL artifact" >&2; exit 1 ;;
esac
curl -fsSL --retry 5 -o "$dir/$asset" \
  "https://github.com/queria-io/fdl/releases/download/cli-v$FDL_VERSION/$asset"
echo "$FDL_SHA256  $dir/$asset" | sha256sum -c -
if [[ "$asset" == *.whl ]]; then
  uv venv --no-project --python 3.13 "$dir/venv"
  uv pip install --python "$dir/venv/bin/python" "$dir/$asset"
  cli="$dir/venv/bin/fdl"
  [[ "$("$cli" --version)" == "fdl $FDL_VERSION" ]] || { echo "FDL version mismatch" >&2; exit 1; }
else
  tar -xzf "$dir/$asset" -C "$dir" fdl
  cli="$dir/fdl"
  "$cli" --version
fi
echo "path=$cli" >> "$GITHUB_OUTPUT"
