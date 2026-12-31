#!/usr/bin/env bash
# The caller supplies a version and digest resolved together by fdl_versions.py.
set -euo pipefail
dir="$RUNNER_TEMP/fdl-v2"
mkdir "$dir"
curl -fsSL --retry 5 -o "$dir/fdl.tar.gz" \
  "https://github.com/queria-io/fdl/releases/download/cli-v$FDL_VERSION/fdl-x86_64-unknown-linux-gnu.tar.gz"
echo "$FDL_SHA256  $dir/fdl.tar.gz" | sha256sum -c -
tar -xzf "$dir/fdl.tar.gz" -C "$dir" fdl
"$dir/fdl" --version
echo "path=$dir/fdl" >> "$GITHUB_OUTPUT"
