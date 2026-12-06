#!/bin/sh
# 构建 Linux 交付包：dist/rcs-web-<version>-linux-x64.tar.gz
#
# 用法：sh deploy/native/package.sh [version]
#   OPENTCS_DIST 指定则把 kernel 发行版打进包（离线交付必需）
set -e

REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
VERSION=${1:-0.1.0}
NAME=rcs-web-$VERSION
OUT=$REPO_ROOT/dist
PKG=$OUT/$NAME
DIST=${OPENTCS_DIST:-/root/opentcs-src/opentcs-kernel/build/install/opentcs-kernel}

rm -rf "$PKG" "$OUT/$NAME-linux-x64.tar.gz"
mkdir -p "$PKG"

echo "[package] backend"
mkdir -p "$PKG/backend"
(cd "$REPO_ROOT/backend" && tar cf - \
  --exclude=.venv --exclude=__pycache__ --exclude='*.pyc' --exclude=.pytest_cache \
  --exclude=.ruff_cache --exclude=data --exclude='*.db' .) | (cd "$PKG/backend" && tar xf -)

echo "[package] web dist"
if [ ! -f "$REPO_ROOT/web/dist/index.html" ]; then
  echo "ERROR: web/dist 不存在，先构建：cd web && pnpm i && pnpm build" >&2
  exit 1
fi
mkdir -p "$PKG/web" && cp -a "$REPO_ROOT/web/dist" "$PKG/web/"

echo "[package] kernel distribution"
if [ -d "$DIST" ]; then
  mkdir -p "$PKG/kernel" && cp -a "$DIST"/. "$PKG/kernel/"
  rm -rf "$PKG/kernel/data"   # 不打包现场数据；首次启动自动种子
else
  echo "WARN: OPENTCS_DIST 不存在，跳过 kernel（安装时需单独提供）" >&2
fi

echo "[package] deploy / docs / scripts"
cp -a "$REPO_ROOT/deploy" "$PKG/"
if [ -d "$REPO_ROOT/docs" ]; then
  cp -a "$REPO_ROOT/docs" "$PKG/"
else
  echo "[package] WARN: docs/ 不存在，跳过（docs/ 被 .gitignore 忽略）" >&2
fi
cp -a "$REPO_ROOT/scripts" "$PKG/"
cp -a "$REPO_ROOT/README.md" "$PKG/"

echo "[package] archive"
mkdir -p "$OUT"
tar czf "$OUT/$NAME-linux-x64.tar.gz" -C "$OUT" "$NAME"
echo "OK: $OUT/$NAME-linux-x64.tar.gz ($(du -h "$OUT/$NAME-linux-x64.tar.gz" | cut -f1))"
