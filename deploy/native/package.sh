#!/bin/sh
# Build in a clean checkout after pnpm build. OPENTCS_DIST is optional.
set -eu
DIR=$(cd "$(dirname "$0")" && pwd)
set -- --platform linux-x64 --version "${1:-local}"
if [ -n "${OPENTCS_DIST:-}" ]; then
  set -- "$@" --kernel-dist "$OPENTCS_DIST"
fi
exec python3 "$DIR/package_native.py" "$@"
