#!/bin/sh
# 路线 A：现场离线部署包
# 在有外网的构建机执行：构建 3 个应用镜像 + docker save 离线包 + 部署文件打包
# 在解压后 deploy/docker 目录执行 ./init-env.sh，再加载镜像并启动服务
set -eu

REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
DOCKER_DIR="$REPO_ROOT/deploy/docker"
OUT_DIR="$DOCKER_DIR/dist"
if [ -z "${IMAGE_TAG:-}" ]; then
  version=$(sed -n 's/^version = "\([^"]*\)"$/\1/p' "$REPO_ROOT/backend/pyproject.toml")
  [ -n "$version" ] || { echo "Missing backend project version" >&2; exit 1; }
  IMAGE_TAG="v$version"
fi
export IMAGE_PREFIX=rcs-web IMAGE_TAG
TAG=$IMAGE_TAG
export MINIO_IMAGE="${MINIO_IMAGE:-cgr.dev/chainguard/minio:latest}"

echo "== 1) 组装 kernel 发行目录（需要 OPENTCS_DIST 或 OPENTCS_RELEASE_URL）=="
sh "$DOCKER_DIR/prepare_kernel_dist.sh"

echo "== 2) 构建镜像（tag=${TAG}）=="
cd "$REPO_ROOT"
docker compose --env-file /dev/null -f deploy/docker/docker-compose.yml pull db minio mqtt
docker compose --env-file /dev/null -f deploy/docker/docker-compose.yml build \
  --build-arg IMAGE_TAG="$TAG"

echo "== 3) 导出离线镜像包 =="
mkdir -p "$OUT_DIR"
docker save \
  rcs-web/kernel:"$TAG" \
  rcs-web/backend:"$TAG" \
  rcs-web/web:"$TAG" \
  postgres:16-alpine \
  eclipse-mosquitto:2 \
  "$MINIO_IMAGE" \
  -o "$OUT_DIR/rcs-web-images.tar"

echo "== 4) 部署文件打包 =="
set -- \
  deploy/docker/init-env.sh \
  deploy/docker/docker-compose.yml \
  deploy/docker/docker-compose.mqtt-secure.yml \
  deploy/docker/docker-compose.minio-tls.yml \
  deploy/docker/README.md \
  deploy/docker/CERTIFICATES.md \
  deploy/docker/config/mosquitto.conf \
  deploy/docker/mqtt-secure/setup.sh \
  deploy/docker/mqtt-secure/mosquitto.conf \
  deploy/docker/minio-tls/setup.sh \
  deploy/docker/backup.sh \
  deploy/docker/restore-drill.sh \
  deploy/docker/check-certs.sh \
  deploy/docker/backup-cron.example \
  deploy/docker/backup.env.example
# Ship a configuration template matching the saved images. Never archive local settings.
sed -e "s|^IMAGE_TAG=.*|IMAGE_TAG=$TAG|" -e 's/^APP_PULL_POLICY=.*/APP_PULL_POLICY=never/' \
    deploy/docker/.env.example > "$OUT_DIR/.env.example"
printf 'MINIO_IMAGE=%s\n' "$MINIO_IMAGE" >> "$OUT_DIR/.env.example"
mkdir -p "$OUT_DIR/deploy/docker"
mv "$OUT_DIR/.env.example" "$OUT_DIR/deploy/docker/"
tar -czf "$OUT_DIR/rcs-web-docker-bundle.tar.gz" -C "$REPO_ROOT" "$@" \
    -C "$OUT_DIR" deploy/docker/.env.example

echo "== 完成 =="
ls -lh "$OUT_DIR"
echo "After loading images, run ./init-env.sh in deploy/docker, review .env and run docker compose up -d --no-build --pull never"
