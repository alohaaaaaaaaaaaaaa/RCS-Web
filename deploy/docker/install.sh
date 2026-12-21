#!/bin/sh
# Install RCS-Web on a fresh Docker host.
#
#   ./install.sh                    clean site: no demo data, no scheduled reset
#   ./install.sh --demo             load the demo seed and start vda + center
#   ./install.sh --demo --reset     also install the daily demo reset timer
#
# The default public entry is HTTP on port 80. Use --domain <name> for HTTPS.
set -eu
cd "$(dirname "$0")"

DEMO=0
RESET=0
DOMAIN="${DEMO_DOMAIN:-:80}"
DOMAIN_SET=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --demo) DEMO=1 ;;
    --reset) RESET=1 ;;
    --domain) shift; [ "$#" -gt 0 ] || { echo "--domain needs a value" >&2; exit 1; }; DOMAIN="$1"; DOMAIN_SET=1 ;;
    --domain=*) DOMAIN="${1#--domain=}"; DOMAIN_SET=1 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 1 ;;
  esac
  shift
done
if [ "$RESET" -eq 1 ] && [ "$DEMO" -ne 1 ]; then
  echo "--reset is only valid with --demo" >&2
  exit 1
fi

command -v docker >/dev/null 2>&1 || { echo "Docker is required" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "Docker Compose v2 is required" >&2; exit 1; }
command -v openssl >/dev/null 2>&1 || { echo "openssl is required" >&2; exit 1; }
command -v curl >/dev/null 2>&1 || { echo "curl is required" >&2; exit 1; }

if [ ! -f .env ]; then
  cp demo.env.example .env
  set_env() {
    key="$1"; value="$2"
    if grep -q "^${key}=" .env; then
      sed -i "s|^${key}=.*|${key}=${value}|" .env
    else
      printf '%s=%s\n' "$key" "$value" >> .env
    fi
  }
  set_env SECRET_KEY "$(openssl rand -hex 32)"
  set_env POSTGRES_PASSWORD "$(openssl rand -hex 18)"
  set_env AGENT_TOKEN "$(openssl rand -hex 24)"
  set_env MINIO_ROOT_PASSWORD "$(openssl rand -hex 18)"
  set_env MINIO_APP_PASSWORD "$(openssl rand -hex 18)"
  set_env BOOTSTRAP_TOKEN "$(openssl rand -hex 16)"
  set_env IMAGE_PREFIX "ghcr.io/alohaaaaaaaaaaaaaa/rcs-web"
  set_env IMAGE_TAG "v1.0.6"
  set_env WEB_PORT "127.0.0.1:8090"
  set_env MQTT_PORT "127.0.0.1:1883"
  echo "[install] generated .env with fresh secrets"
else
  echo "[install] using existing .env"
fi

# 不显式传 --domain 时沿用 .env 里已有的 DEMO_DOMAIN（否则重跑会把 HTTPS 静默降级成 :80）
if [ "$DOMAIN_SET" -eq 0 ]; then
  OLD_DOMAIN=$(sed -n 's/^DEMO_DOMAIN=//p' .env | tail -1)
  [ -n "$OLD_DOMAIN" ] && DOMAIN="$OLD_DOMAIN"
fi
# Keep the requested domain/IP mode explicit without rewriting user edits.
if grep -q '^DEMO_DOMAIN=' .env; then
  sed -i "s|^DEMO_DOMAIN=.*|DEMO_DOMAIN=${DOMAIN}|" .env
else
  printf 'DEMO_DOMAIN=%s\n' "$DOMAIN" >> .env
fi
if [ "$DEMO" -eq 1 ]; then
  sed -i 's|^CENTER_URL=.*|CENTER_URL=http://center:8000|' .env
  grep -q '^CENTER_URL=' .env || printf 'CENTER_URL=http://center:8000\n' >> .env
  PROFILES="--profile vda --profile center"
  compose() { docker compose $PROFILES -f docker-compose.yml -f docker-compose.demo.yml "$@"; }
else
  sed -i 's|^CENTER_URL=.*|CENTER_URL=|' .env
  grep -q '^CENTER_URL=' .env || printf 'CENTER_URL=\n' >> .env
  PROFILES=""
  compose() { docker compose -f docker-compose.yml -f docker-compose.demo.yml "$@"; }
fi

echo "[install] pulling images"
compose pull
echo "[install] starting stack"
compose up -d

echo "[install] waiting for backend"
WEB_PORT_VALUE=$(sed -n 's/^WEB_PORT=//p' .env | tail -1)
case "$WEB_PORT_VALUE" in
  "") HOSTPORT="127.0.0.1:8090" ;;
  *:*) HOSTPORT="$WEB_PORT_VALUE" ;;
  *) HOSTPORT="127.0.0.1:$WEB_PORT_VALUE" ;;
esac
HEALTH_URL="${DEMO_HEALTH_URL:-http://$HOSTPORT/api/readyz}"
ready=0
for _ in $(seq 1 60); do
  if curl -fsS "$HEALTH_URL" >/dev/null 2>&1; then ready=1; break; fi
  sleep 2
done
[ "$ready" -eq 1 ] || { echo "[install] backend did not become ready; check: docker compose logs backend" >&2; exit 1; }

echo "[install] waiting for kernel"
KERNEL_PORT_VALUE=$(sed -n 's/^KERNEL_PORT=//p' .env | tail -1)
KERNEL_PORT_VALUE=${KERNEL_PORT_VALUE:-55200}
kready=0
for _ in $(seq 1 60); do
  if compose exec -T kernel wget -q -O /dev/null \
      "http://127.0.0.1:${KERNEL_PORT_VALUE}/v1/kernel/version" >/dev/null 2>&1; then
    kready=1
    break
  fi
  sleep 2
done
[ "$kready" -eq 1 ] || { echo "[install] kernel did not become ready; check: docker compose logs kernel" >&2; exit 1; }

if [ "$DEMO" -eq 1 ]; then
  BASELINE=/var/lib/rcs-demo/baseline
  echo "[install] installing demo seed into $BASELINE"
  sudo mkdir -p "$BASELINE"
  sudo cp -f demo-seed/opentcs.dump demo-seed/minio-data.tar.gz demo-seed/kernel-data.tar.gz demo-seed/mqtt-data.tar.gz demo-seed/SHA256SUMS "$BASELINE"/
  echo "[install] loading demo baseline"
  sudo DEMO_SNAPSHOT_DIR="$BASELINE" ./demo-reset.sh
fi

if [ "$RESET" -eq 1 ]; then
  ROOT=$(pwd)
  echo "[install] installing daily demo reset timer (04:00)"
  sudo tee /etc/systemd/system/rcs-demo-reset.service >/dev/null <<SERVICE
[Unit]
Description=RCS-Web demo reset
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$ROOT
Environment=DEMO_SNAPSHOT_DIR=/var/lib/rcs-demo/baseline
ExecStart=$ROOT/demo-reset.sh
SERVICE
  sudo cp demo-reset.timer.example /etc/systemd/system/rcs-demo-reset.timer
  sudo systemctl daemon-reload
  sudo systemctl enable --now rcs-demo-reset.timer
fi

if [ "$DEMO" -eq 1 ]; then
  echo "Demo URL: http://<server-ip> or your configured domain"
  echo "Demo login: admin / admin123"
else
  echo "Site URL: http://<server-ip> or your configured domain"
  echo "First visit: complete the setup wizard"
fi
