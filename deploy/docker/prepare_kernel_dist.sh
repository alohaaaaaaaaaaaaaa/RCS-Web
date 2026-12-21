#!/bin/sh
# 组装 kernel 镜像构建目录（build/kernel-dist）：
#   1) 本地已构建的 kernel 发行版（OPENTCS_DIST）
#   2) 或官方 openTCS 7.5.0 发行包（OPENTCS_RELEASE_URL，需要 unzip；供 CI/外网构建机）
# 组装 = 官方发行版 + 我方配置覆盖（deploy/kernel/config + seed），不改源码。
#
# 用法：
#   OPENTCS_DIST=/path/to/opentcs-kernel sh deploy/docker/prepare_kernel_dist.sh
#   OPENTCS_RELEASE_URL=... sh deploy/docker/prepare_kernel_dist.sh   # CI 用
set -eu

REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
OUT="$REPO_ROOT/deploy/docker/build/kernel-dist"

DEFAULT_URL=https://github.com/openTCS/opentcs/releases/download/v7.5.0/opentcs-7.5.0-bin.zip
URL=${OPENTCS_RELEASE_URL:-$DEFAULT_URL}
EXPECTED=${OPENTCS_RELEASE_SHA256:-e3d3ed62dda3bcae06f02160589bb528d48123c317d0f6097d9af7cf99aaabb7}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
if [ -n "${OPENTCS_DIST:-}" ]; then
  SRC=$OPENTCS_DIST
else
  echo "[kernel-dist] downloading openTCS"
  command -v unzip >/dev/null 2>&1 || { echo "ERROR: 需要 unzip" >&2; exit 1; }
  curl -fsSL --retry 3 "$URL" -o "$work/kernel.zip"
  if command -v sha256sum >/dev/null 2>&1; then
    digest=$(sha256sum "$work/kernel.zip")
  else
    digest=$(shasum -a 256 "$work/kernel.zip")
  fi
  [ "${digest%% *}" = "$EXPECTED" ] || { echo "Kernel SHA-256 mismatch" >&2; exit 1; }
  unzip -q "$work/kernel.zip" -d "$work"
  LIB=$(find "$work" -type d -path '*/opentcs-kernel/lib' | head -1)
  SRC=${LIB%/lib}
fi
[ -n "$SRC" ] && [ -d "$SRC/lib" ] && [ -d "$SRC/config" ] || {
  echo "ERROR: 未找到有效的内核发行目录" >&2; exit 1;
}
# Never embed a local kernel's live model, service credentials or TLS stores in an image.
mkdir -p "$work/dist/config" "$work/dist/seed" "$work/dist/data"
cp -a "$SRC/lib" "$work/dist/"
for file in "$SRC/config/opentcs-kernel-defaults-baseline.properties" "$SRC"/LICENSE* "$SRC"/NOTICE*; do
  if [ -f "$file" ]; then
    case "$file" in
      */config/*) cp "$file" "$work/dist/config/" ;;
      *) cp "$file" "$work/dist/" ;;
    esac
  fi
done
mkdir -p "$(dirname "$OUT")"
rm -rf "$OUT"
mv "$work/dist" "$OUT"

# 配置覆盖（端口模板/日志/VDA5050 参数 + 初始种子模型）
echo "[kernel-dist] applying config overlay"
cp "$REPO_ROOT/deploy/kernel/config/opentcs-kernel.properties" "$OUT/config/"
cp "$REPO_ROOT/deploy/kernel/config/logging.config" "$OUT/config/"
cp "$REPO_ROOT/deploy/kernel/seed/Empty.xml" "$REPO_ROOT/deploy/kernel/seed/Demo-01.xml" "$OUT/seed/"
# VDA5050 适配器 jar：本地构建产物（如有）一并带走；官方发行包含则跳过
VDA_JAR=$(find "$REPO_ROOT/deploy" -name 'opentcs-commadapter-vda5050*.jar' 2>/dev/null | head -1)
if [ -n "$VDA_JAR" ] && ! find "$OUT/lib" -name 'opentcs-commadapter-vda5050*.jar' | grep -q .; then
  mkdir -p "$OUT/lib/openTCS-extensions"
  cp "$VDA_JAR" "$OUT/lib/openTCS-extensions/"
fi

echo "[kernel-dist] ready: $OUT"
ls "$OUT" | head -8
