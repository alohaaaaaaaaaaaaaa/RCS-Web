#!/bin/sh
# Install RCS-Web on a Docker host.
#
#   ./install.sh                    empty site with an administrator setup wizard
#   ./install.sh --demo             demo with simulated vehicles
#   ./install.sh --demo --reset     also install the daily demo reset timer
#   ./install.sh --domain NAME      enable HTTPS for a DNS name
#   ./install.sh --source           always build the checked-out code
#   IMAGE_PREFIX=... IMAGE_TAG=... ./install.sh --prebuilt
#   Without a domain, open http://<server-ip> on port 80.
set -eu
cd "$(dirname "$0")"
umask 077

fail() { echo "[install] $*" >&2; exit 1; }
MODE=auto
DEMO=0
RESET=0
DOMAIN=${DEMO_DOMAIN:-}
while [ "$#" -gt 0 ]; do
  case "$1" in
    --demo) DEMO=1 ;;
    --prebuilt|--source)
      [ "$MODE" = auto ] || fail "Choose one of --prebuilt and --source"
      MODE=${1#--} ;;
    --reset) RESET=1 ;;
    --domain) shift; [ -n "${1:-}" ] || fail "--domain needs a value"; DOMAIN=$1 ;;
    --domain=*) DOMAIN=${1#--domain=}; [ -n "$DOMAIN" ] || fail "--domain needs a value" ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) fail "Unknown argument: $1. Run ./install.sh --help" ;;
  esac
  shift
done
if [ "$RESET" -eq 1 ]; then
  [ "$DEMO" -eq 1 ] || fail "--reset is only valid with --demo"
  command -v systemctl >/dev/null && command -v sudo >/dev/null ||
    fail "--reset needs systemd and sudo. Use --demo for a regular demo."
fi
if [ "$MODE" = prebuilt ]; then
  : "${IMAGE_PREFIX:?Specify the trusted image prefix}"
  : "${IMAGE_TAG:?Specify the verified release tag}"
  [ "$IMAGE_TAG" != latest ] || fail "Provide an explicit release tag"
fi
command -v docker >/dev/null 2>&1 || fail "Install Docker and Docker Compose first."
docker compose version --short 2>/dev/null |
  awk -F. '{sub(/^v/, "", $1); ok=($1+0>2 || ($1+0==2 && ($2+0>24 || ($2+0==24 && $3+0>=4))))} END{exit !ok}' ||
  fail "Docker Compose 2.24.4 or newer is required."
docker info >/dev/null 2>&1 || fail "Start Docker and check your permission to use it."

# Protect a site that was deployed with extra files (for example, TLS overlays).
# Explicit -f arguments would otherwise silently replace its COMPOSE_FILE list.
if [ -n "${COMPOSE_FILE:-}" ] || { [ -f .env ] && grep -Eq '^[[:space:]]*(export[[:space:]]+)?COMPOSE_FILE[[:space:]]*=' .env; }; then
  fail "Custom COMPOSE_FILE detected. Upgrade with the original Compose files to preserve your configuration."
fi
if [ -f .env ]; then
  config=.env
  if grep -qx 'RCS_DEMO=true' .env; then
    DEMO=1
  elif [ "$DEMO" -eq 1 ]; then
    fail "This directory has a site configuration. Use a separate checkout for --demo."
  fi
elif [ "$DEMO" -eq 1 ]; then
  config=demo.env.example
else
  config=.env.example
fi
if [ -z "$DOMAIN" ]; then DOMAIN=$(sed -n 's/^DEMO_DOMAIN=//p' "$config" | tail -1); fi
DOMAIN=${DOMAIN:-:80}
case "$DOMAIN" in
  :80) ;;
  [-.]*|*..*|*[!a-zA-Z0-9.-]*) fail "Provide a hostname such as rcs.example.com for --domain" ;;
esac
export DEMO_DOMAIN="$DOMAIN"

# Resolve Compose's project name before generating credentials or touching images.
project=$(docker compose --env-file "$config" -f docker-compose.yml -f docker-compose.demo.yml config |
  sed -n 's/^name: //p')
[ -n "$project" ] || fail "Cannot resolve Compose project name."
existing=$(docker ps -aq --filter "label=com.docker.compose.project=$project")
if [ ! -f .env ]; then
  volumes=$(docker volume ls -q --filter "name=^${project}_(pgdata|miniodata|kerneldata|mqttdata)$")
  [ -z "$existing$volumes" ] || fail "Project $project already exists. Use its original directory and .env."
elif [ -n "$existing" ]; then
  metadata=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}|{{index .Config.Labels "com.docker.compose.project.config_files"}}' $existing)
  while IFS='|' read -r dir files; do
    [ -n "$dir" ] && [ "$(cd "$dir" && pwd -P)" = "$(pwd -P)" ] ||
      fail "Project $project belongs to another directory. Use its original checkout."
    [ "$files" = "$dir/docker-compose.yml,$dir/docker-compose.demo.yml" ] ||
      fail "Project $project uses different Compose files. Upgrade with the original configuration."
  done <<EOF
$metadata
EOF
fi

get_env() { sed -n "s/^$1=//p" .env | tail -1; }
set_env() {
  case "$2" in *[!a-zA-Z0-9_.:/-]*) fail "Invalid value for $1" ;; esac
  VALUE="$2" awk -v key="$1" '
    index($0,key "=")==1 { if (!found++) print key "=" ENVIRON["VALUE"]; next }
    {print}
    END { if (!found) print key "=" ENVIRON["VALUE"] }
  ' .env > "$env_tmp"
  mv "$env_tmp" .env
  env_tmp=$(mktemp .env.XXXXXX)
}
env_tmp=$(mktemp .env.XXXXXX)
trap 'rm -f "$env_tmp"' EXIT
if [ ! -f .env ]; then
  # Generate the complete configuration before publishing it. No secret in argv.
  while IFS= read -r line || [ -n "$line" ]; do
    key=${line%%=*}
    case "$key" in
      SECRET_KEY|POSTGRES_PASSWORD|AGENT_TOKEN|MINIO_ROOT_PASSWORD|MINIO_APP_PASSWORD|BOOTSTRAP_TOKEN|KERNEL_API_KEY)
        secret=$(od -An -N32 -tx1 /dev/urandom | tr -d '[:space:]')
        [ "${#secret}" = 64 ] || fail "Cannot generate secrets from /dev/urandom"
        line="$key=$secret" ;;
    esac
    printf '%s\n' "$line"
  done <"$config" >"$env_tmp"
  mv "$env_tmp" .env
  env_tmp=$(mktemp .env.XXXXXX)
  echo "[install] generated .env with fresh secrets"
fi
chmod 600 .env
set_env DEMO_DOMAIN "$DOMAIN"
# Publish Caddy on the server IP by default. Keep explicit bindings on reruns.
if [ -z "$(get_env CADDY_HTTP_PORT)" ]; then
  set_env CADDY_HTTP_PORT "${CADDY_HTTP_PORT:-80}"
fi
if [ -z "$(get_env CADDY_HTTPS_PORT)" ]; then
  set_env CADDY_HTTPS_PORT "${CADDY_HTTPS_PORT:-443}"
fi
PROFILES=""
SERVICES="backend web kernel"
if [ "$DEMO" -eq 1 ]; then
  set_env CENTER_URL http://center:8000
  PROFILES="--profile vda --profile center"
  SERVICES="$SERVICES vda-sim"
fi
compose() { docker compose $PROFILES -f docker-compose.yml -f docker-compose.demo.yml "$@"; }

# Only a clean GitHub checkout is eligible for automatic prebuilt images.
# Never mix older images or a partial release with the checked-out application.
matching_images() {
  command -v git >/dev/null 2>&1 || return 1
  [ -e ../../.git ] || return 1
  rev=$(git rev-parse --verify HEAD) || return 1
  dirty=$(git status --porcelain --untracked-files=normal) || return 1
  [ -z "$dirty" ] || return 1
  remote=$(git remote get-url origin 2>/dev/null) || return 1
  slug=$(printf '%s' "$remote" | tr '[:upper:]' '[:lower:]' |
    sed -nE 's#^(https://github\.com/|git@github\.com:)([a-z0-9-]+/rcs-web)(\.git)?$#\2#p')
  [ -n "$slug" ] || return 1
  echo "[install] checking GHCR for images matching $rev"
  for service in $SERVICES; do
    ref="ghcr.io/$slug/$service:sha-$rev"
    docker pull -q "$ref" >/dev/null 2>&1 || return 1
    label=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$ref") || return 1
    [ "$label" = "$rev" ] || return 1
  done
  export IMAGE_PREFIX="ghcr.io/$slug" IMAGE_TAG="sha-$rev"
}

if [ "$MODE" = prebuilt ]; then
  APP_PULL_POLICY=always compose pull --policy always $SERVICES
elif [ "$MODE" = auto ] && matching_images; then
  echo "[install] using images for the checked-out commit"
else
  echo "[install] building from this checkout (the first build can take several minutes)"
  export IMAGE_PREFIX="$project" IMAGE_TAG=local
  sh ./prepare_kernel_dist.sh
  compose build $SERVICES
fi
set_env IMAGE_PREFIX "$IMAGE_PREFIX"
set_env IMAGE_TAG "$IMAGE_TAG"
set_env APP_PULL_POLICY never
export APP_PULL_POLICY=never
echo "[install] starting stack"
compose up -d --no-build

# Check the browser-facing route, including nginx, without requiring host curl.
echo "[install] waiting for the web API"
ready=0
for _ in $(seq 1 60); do
  if compose exec -T web wget -q -T 4 -O /dev/null http://127.0.0.1/api/readyz; then
    ready=1
    break
  fi
  sleep 2
done
[ "$ready" -eq 1 ] || fail "API unavailable. Check docker compose logs backend web"

if [ "$DEMO" -eq 1 ]; then
  # Retrying an install must not discard orders, users or changes to the demo.
  populated=$(compose exec -T db psql -XAtq -U opentcs -d opentcs -v ON_ERROR_STOP=1 \
    -c 'SELECT EXISTS (SELECT FROM users) OR EXISTS (SELECT FROM site)')
  case "$populated" in
    f) DEMO_SNAPSHOT_DIR="$PWD/demo-seed" ./demo-reset.sh ;;
    t) echo "[install] keeping existing demo data" ;;
    *) fail "Could not confirm the database is empty. Skipping demo restore." ;;
  esac
fi

if [ "$RESET" -eq 1 ]; then
  ROOT=$(pwd)
  BASELINE=/var/lib/rcs-demo/baseline
  echo "[install] installing daily demo reset timer (04:00)"
  sudo mkdir -p "$BASELINE"
  sudo cp -f demo-seed/opentcs.dump demo-seed/minio-data.tar.gz demo-seed/kernel-data.tar.gz demo-seed/mqtt-data.tar.gz demo-seed/SHA256SUMS "$BASELINE"/
  sudo tee /etc/systemd/system/rcs-demo-reset.service >/dev/null <<SERVICE
[Unit]
Description=RCS-Web demo reset
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$ROOT
Environment=DEMO_SNAPSHOT_DIR=$BASELINE
ExecStart=$ROOT/demo-reset.sh
SERVICE
  sudo cp demo-reset.timer.example /etc/systemd/system/rcs-demo-reset.timer
  sudo systemctl daemon-reload
  sudo systemctl enable --now rcs-demo-reset.timer
fi

if [ "$DOMAIN" = :80 ]; then target=80; else target=443; fi
binding=$(compose port caddy "$target")
port=${binding##*:}
host=${binding%:*}
suffix=
if [ "$port" != "$target" ]; then suffix=":$port"; fi
if [ "$DOMAIN" = :80 ]; then
  case "$host" in
    0.0.0.0|'[::]')
      echo "Open http://<server-ip>$suffix or http://127.0.0.1$suffix on the server."
      echo "Allow TCP $port from trusted clients in the firewall and cloud security group."
      ;;
    *) echo "Open http://$host$suffix" ;;
  esac
  echo "HTTP is unencrypted. Use --domain with a DNS name for HTTPS before entering production credentials."
else
  echo "Open https://$DOMAIN$suffix"
fi
if [ "$DEMO" -eq 1 ]; then
  echo "Demo access is shared. Use simulated vehicles and test data only."
  if [ "$populated" = f ]; then echo "Demo login: admin / admin123"; fi
elif [ "$(compose exec -T db psql -XAtq -U opentcs -d opentcs -c 'SELECT EXISTS (SELECT FROM users)')" = f ]; then
  echo "Create the first administrator in the setup wizard."
  if [ -t 1 ] && [ "${CI:-}" != true ]; then
    printf 'Initialization token (keep private): %s\n' "${BOOTSTRAP_TOKEN:-$(get_env BOOTSTRAP_TOKEN)}"
  else
    echo "Read BOOTSTRAP_TOKEN from deploy/docker/.env"
  fi
fi
