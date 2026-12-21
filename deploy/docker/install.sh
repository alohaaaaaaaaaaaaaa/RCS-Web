#!/bin/sh
# Install RCS-Web on a fresh Docker host.
#
#   ./install.sh                    clean site: no demo data, no scheduled reset
#   ./install.sh --demo             load the demo seed and start vda + center
#   ./install.sh --demo --reset     also install the daily demo reset timer
#
# Local HTTP by default. Use --domain <name> for a public HTTPS listener.
#   IMAGE_PREFIX=... IMAGE_TAG=... ./install.sh --prebuilt
set -eu
cd "$(dirname "$0")"

umask 077
PREBUILT=0
DEMO=0
RESET=0
DOMAIN="${DEMO_DOMAIN:-:80}"
DOMAIN_SET=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --demo) DEMO=1 ;;
    --prebuilt) PREBUILT=1 ;;
    --reset) RESET=1 ;;
    --domain) shift; [ "$#" -gt 0 ] || { echo "--domain needs a value" >&2; exit 1; }; DOMAIN="$1"; DOMAIN_SET=1 ;;
    --domain=*) DOMAIN="${1#--domain=}"; DOMAIN_SET=1 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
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

set_env() {
  # Restrict substitutions to the simple, single-line settings used below.
  case "$2" in *[!a-zA-Z0-9_.:/-]*) echo "Invalid value for $1" >&2; exit 1 ;; esac
  awk -v key="$1" -v val="$2" '
    index($0,key "=")==1 { if (!found++) print key "=" val; next }
    {print}
    END { if (!found) print key "=" val }
  ' .env > "$env_tmp"
  mv "$env_tmp" .env
  env_tmp=$(mktemp .env.XXXXXX)
}
env_tmp=$(mktemp .env.XXXXXX)
trap 'rm -f "$env_tmp"' EXIT
if [ "$PREBUILT" -eq 1 ]; then
  : "${IMAGE_PREFIX:?Specify the trusted image prefix}"
  : "${IMAGE_TAG:?Specify the verified release tag}"
  [ "$IMAGE_TAG" != latest ] || { echo "Provide an explicit release tag" >&2; exit 1; }
fi
if [ ! -f .env ]; then
  if [ "$DEMO" -eq 1 ]; then cp demo.env.example .env; else cp .env.example .env; fi
  for key in SECRET_KEY POSTGRES_PASSWORD AGENT_TOKEN MINIO_ROOT_PASSWORD MINIO_APP_PASSWORD BOOTSTRAP_TOKEN KERNEL_API_KEY; do
    set_env "$key" "$(openssl rand -hex 32)"
  done
  echo "[install] generated .env with fresh secrets"
elif [ "$DEMO" -eq 1 ] && ! grep -qx 'RCS_DEMO=true' .env; then
  echo "Demo restore requires a dedicated RCS_DEMO=true project. Existing data was left intact." >&2
  exit 1
fi
chmod 600 .env
if [ "$DOMAIN_SET" -eq 0 ]; then
  OLD_DOMAIN=$(sed -n 's/^DEMO_DOMAIN=//p' .env | tail -1)
  [ -z "$OLD_DOMAIN" ] || DOMAIN="$OLD_DOMAIN"
fi
set_env DEMO_DOMAIN "$DOMAIN"
if [ "$DOMAIN" = :80 ]; then
  set_env CADDY_HTTP_PORT 127.0.0.1:80
  set_env CADDY_HTTPS_PORT 127.0.0.1:443
else
  set_env CADDY_HTTP_PORT 80
  set_env CADDY_HTTPS_PORT 443
fi
if [ "$DEMO" -eq 1 ]; then
  set_env CENTER_URL http://center:8000
  PROFILES="--profile vda --profile center"
else
  PROFILES=""
fi
compose() { docker compose $PROFILES -f docker-compose.yml -f docker-compose.demo.yml "$@"; }
if [ "$PREBUILT" -eq 1 ]; then
  set_env IMAGE_PREFIX "$IMAGE_PREFIX"
  set_env IMAGE_TAG "$IMAGE_TAG"
  APP_PULL_POLICY=always compose pull
else
  export IMAGE_PREFIX=rcs-web IMAGE_TAG=local
  set_env IMAGE_PREFIX "$IMAGE_PREFIX"
  set_env IMAGE_TAG "$IMAGE_TAG"
  sh ./prepare_kernel_dist.sh
  echo "[install] building the checked-out application"
  compose build
fi
# Later restarts and scheduled demo resets must use these same application images.
set_env APP_PULL_POLICY never
echo "[install] starting stack"
APP_PULL_POLICY=never compose up -d --no-build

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

# The readiness probe above authenticates the kernel request from inside the BFF.
if [ "$DEMO" -eq 1 ]; then
  BASELINE=/var/lib/rcs-demo/baseline
  echo "[install] installing demo seed into $BASELINE"
  sudo mkdir -p "$BASELINE"
  sudo cp -f demo-seed/opentcs.dump demo-seed/minio-data.tar.gz demo-seed/kernel-data.tar.gz demo-seed/mqtt-data.tar.gz demo-seed/SHA256SUMS "$BASELINE"/
  echo "[install] loading demo baseline"
  sudo DEMO_SNAPSHOT_DIR="$BASELINE" DEMO_HEALTH_URL="$HEALTH_URL" ./demo-reset.sh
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
  echo "Demo URL: http://127.0.0.1 or your configured domain"
  echo "Demo login: admin / admin123"
else
  echo "Site URL: http://127.0.0.1 or your configured domain"
  echo "First visit: complete the setup wizard"
fi
