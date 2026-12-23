#!/bin/sh
# 准备 kernel 镜像所需的发行版文件（build/kernel-dist）：
#   1) 本地已构建的 kernel 发行版（OPENTCS_DIST）
#   2) 或官方 openTCS 7.5.0 发行包（缺少宿主机工具时复用 Docker 构建基础镜像）
# Dockerfile.kernel 统一编译调度扩展、复制站点配置并生成种子地图。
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
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 3 "$URL" -o "$work/kernel.zip"
  fi
  if [ -f "$work/kernel.zip" ] && command -v unzip >/dev/null 2>&1 &&
      { command -v sha256sum || command -v shasum; } >/dev/null 2>&1; then
    if command -v sha256sum >/dev/null 2>&1; then
      digest=$(sha256sum "$work/kernel.zip")
    else
      digest=$(shasum -a 256 "$work/kernel.zip")
    fi
    [ "${digest%% *}" = "$EXPECTED" ] || { echo "Kernel SHA-256 mismatch" >&2; exit 1; }
    unzip -q "$work/kernel.zip" -d "$work"
  else
    echo "[kernel-dist] using Docker to prepare the verified archive"
    # Only expose the temporary directory, and leave files owned by the installer.
    docker run --rm -i --user "$(id -u):$(id -g)" -v "$work:/work" -w /work \
      python:3.12-slim python - "$URL" "$EXPECTED" <<'PY'
import hashlib
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

archive = Path("kernel.zip")
if not archive.exists():
    with urllib.request.urlopen(sys.argv[1], timeout=60) as source, archive.open("wb") as out:
        shutil.copyfileobj(source, out)
with archive.open("rb") as source:
    if hashlib.file_digest(source, "sha256").hexdigest() != sys.argv[2]:
        raise SystemExit("Kernel SHA-256 mismatch")
with zipfile.ZipFile(archive) as bundle:
    bundle.extractall()
PY
  fi
  LIB=$(find "$work" -type d -path '*/opentcs-kernel/lib' | head -1)
  SRC=${LIB%/lib}
fi
[ -n "$SRC" ] && [ -d "$SRC/lib" ] && [ -d "$SRC/config" ] || {
  echo "ERROR: 未找到有效的内核发行目录" >&2; exit 1;
}
# Never embed a local kernel's live model, service credentials or TLS stores in an image.
mkdir -p "$work/dist/config"
cp -a "$SRC/lib" "$work/dist/"
# Only load the extension compiled from this checkout.
find "$work/dist/lib" -name rcs-dispatch.jar ! -type d -delete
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

# VDA5050 适配器 jar：本地构建产物（如有）一并带走；官方发行包含则跳过
VDA_JAR=$(find "$REPO_ROOT/deploy" -name 'opentcs-commadapter-vda5050*.jar' 2>/dev/null | head -1)
if [ -n "$VDA_JAR" ] && ! find "$OUT/lib" -name 'opentcs-commadapter-vda5050*.jar' | grep -q .; then
  mkdir -p "$OUT/lib/openTCS-extensions"
  cp "$VDA_JAR" "$OUT/lib/openTCS-extensions/"
fi

echo "[kernel-dist] ready: $OUT"
ls "$OUT" | head -8
