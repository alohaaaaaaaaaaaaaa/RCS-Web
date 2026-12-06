#!/bin/sh
# 组装 kernel 镜像构建目录（build/kernel-dist）：
#   1) 本地已构建的 kernel 发行版（OPENTCS_DIST）
#   2) 或官方 openTCS 7.5.0 发行包（OPENTCS_RELEASE_URL，需要 unzip；供 CI/外网构建机）
# 组装 = 官方发行版 + 我方配置覆盖（deploy/kernel/config + seed），不改源码。
#
# 用法：
#   OPENTCS_DIST=/path/to/opentcs-kernel sh deploy/docker/prepare_kernel_dist.sh
#   OPENTCS_RELEASE_URL=... sh deploy/docker/prepare_kernel_dist.sh   # CI 用
set -e

REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
OUT="$REPO_ROOT/deploy/docker/build/kernel-dist"

if [ -n "$OPENTCS_DIST" ]; then
  [ -d "$OPENTCS_DIST/lib" ] || { echo "ERROR: OPENTCS_DIST 无效: $OPENTCS_DIST" >&2; exit 1; }
  echo "[kernel-dist] copying from $OPENTCS_DIST"
  rm -rf "$OUT"
  mkdir -p "$OUT"
  cp -a "$OPENTCS_DIST"/. "$OUT"/
elif [ -n "$OPENTCS_RELEASE_URL" ]; then
  echo "[kernel-dist] downloading $OPENTCS_RELEASE_URL"
  command -v unzip >/dev/null 2>&1 || { echo "ERROR: 需要 unzip" >&2; exit 1; }
  rm -rf "$OUT" /tmp/opentcs-release
  mkdir -p /tmp/opentcs-release "$OUT"
  curl -fsSL "$OPENTCS_RELEASE_URL" -o /tmp/opentcs-release/kernel.zip
  unzip -q /tmp/opentcs-release/kernel.zip -d /tmp/opentcs-release/
  # 官方 zip 内通常为 openTCS-Kernel-7.5.0/ 目录（含 bin/lib/config）
  SRC=$(find /tmp/opentcs-release -type d -path '*/opentcs-kernel/lib' -printf '%h\n' | head -1)
  [ -n "$SRC" ] || { echo "ERROR: 未在发行包中找到 lib/ 目录" >&2; exit 1; }
  cp -a "$SRC"/. "$OUT"/
else
  echo "ERROR: 需要 OPENTCS_DIST 或 OPENTCS_RELEASE_URL" >&2
  exit 1
fi

# 配置覆盖（端口模板/日志/VDA5050 参数 + 初始种子模型）
echo "[kernel-dist] applying config overlay"
cp "$REPO_ROOT/deploy/kernel/config/opentcs-kernel.properties" "$OUT/config/"
cp "$REPO_ROOT/deploy/kernel/config/logging.config" "$OUT/config/"
mkdir -p "$OUT/data"
cp "$REPO_ROOT/deploy/kernel/seed/Demo-01.xml" "$OUT/data/model.xml"
# VDA5050 适配器 jar：本地构建产物（如有）一并带走；官方发行包含则跳过
VDA_JAR=$(find "$REPO_ROOT/deploy" -name 'opentcs-commadapter-vda5050*.jar' 2>/dev/null | head -1)
if [ -n "$VDA_JAR" ] && ! find "$OUT/lib" -name 'opentcs-commadapter-vda5050*.jar' | grep -q .; then
  mkdir -p "$OUT/lib/openTCS-extensions"
  cp "$VDA_JAR" "$OUT/lib/openTCS-extensions/"
fi

echo "[kernel-dist] ready: $OUT"
ls "$OUT" | head -8
