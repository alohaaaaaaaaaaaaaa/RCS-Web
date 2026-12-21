#!/bin/sh
# Build in a clean checkout after pnpm build. OPENTCS_DIST is optional.
set -eu
DIR=$(cd "$(dirname "$0")" && pwd)
version=${1:-}
set -- --platform linux-x64
if [ -n "$version" ]; then
  set -- "$@" --version "$version"
fi
if [ -n "${OPENTCS_DIST:-}" ]; then
  set -- "$@" --kernel-dist "$OPENTCS_DIST"
fi
exec python3 "$DIR/package_native.py" "$@"
