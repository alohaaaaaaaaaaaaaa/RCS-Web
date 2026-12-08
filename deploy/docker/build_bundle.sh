#!/bin/sh
# 路线 A：现场离线部署包
# 在有外网的构建机执行：构建 3 个应用镜像 + docker save 离线包 + 部署文件打包
# 现场只需：docker load -i rcs-web-images.tar && docker compose up -d
set -e

REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
DOCKER_DIR="$REPO_ROOT/deploy/docker"
OUT_DIR="$DOCKER_DIR/dist"
TAG="${IMAGE_TAG:-latest}"

echo "== 1) 组装 kernel 发行目录（需要 OPENTCS_DIST 或 OPENTCS_RELEASE_URL）=="
sh "$DOCKER_DIR/prepare_kernel_dist.sh"

echo "== 2) 构建镜像（tag=$TAG）=="
cd "$REPO_ROOT"
docker compose -f deploy/docker/docker-compose.yml build \
  --build-arg IMAGE_TAG="$TAG"

echo "== 3) 导出离线镜像包 =="
mkdir -p "$OUT_DIR"
docker save \
  rcs-web/kernel:"$TAG" \
  rcs-web/backend:"$TAG" \
  rcs-web/web:"$TAG" \
  postgres:16-alpine \
  eclipse-mosquitto:2 \
  cgr.dev/chainguard/minio:latest \
  -o "$OUT_DIR/rcs-web-images.tar"

echo "== 4) 部署文件打包 =="
set -- \
  deploy/docker/docker-compose.yml \
  deploy/docker/docker-compose.mqtt-secure.yml \
  deploy/docker/docker-compose.minio-tls.yml \
  deploy/docker/.env.example \
  deploy/docker/README.md \
  deploy/docker/CERTIFICATES.md \
  deploy/docker/config/mosquitto.conf \
  deploy/docker/minio-tls/setup.sh \
  deploy/docker/backup.sh \
  deploy/docker/restore-drill.sh \
  deploy/docker/check-certs.sh \
  deploy/docker/backup-cron.example \
  deploy/docker/backup.env.example
# docs/ 在 .gitignore 里，可能是本地内部文档：存在则带上，不存在不阻断交付包
if [ -f "$REPO_ROOT/docs/08-部署手册.md" ]; then
  set -- "$@" docs/08-部署手册.md
else
  echo "[bundle] WARN: docs/08-部署手册.md 不存在，跳过（不影响镜像与 compose）" >&2
fi
tar -czf "$OUT_DIR/rcs-web-docker-bundle.tar.gz" -C "$REPO_ROOT" "$@"

echo "== 完成 =="
ls -lh "$OUT_DIR"
