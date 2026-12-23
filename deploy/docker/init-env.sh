#!/bin/sh
# 在部署机器上生成 .env。已安装的站点只补齐缺失的内核密钥。
set -eu
cd "$(dirname "$0")"
umask 077
case "${1:-}" in
  "") template=.env.example ;;
  --demo) template=demo.env.example ;;
  *) echo "Usage: ./init-env.sh [--demo]" >&2; exit 1 ;;
esac

secret() {
  value=$(od -An -N32 -tx1 /dev/urandom | tr -d '[:space:]')
  [ "${#value}" = 64 ] || { echo "Cannot generate site secrets" >&2; exit 1; }
  printf '%s' "$value"
}

# Respect the last assignment, including Compose's quoted empty values.
has_kernel_key() {
  awk '
    /^[[:space:]]*(export[[:space:]]+)?KERNEL_API_KEY[[:space:]]*=/ {
      sub(/^[^=]*=/, "")
      sub(/[[:space:]]+#.*/, "")
      gsub(/^[[:space:]]+|[[:space:]]+$/, "")
      present = ($0 != "" && $0 != "\"\"" && $0 != "\047\047")
    }
    END {exit !present}
  ' .env
}

tmp=$(mktemp .env.XXXXXX)
trap 'rm -f "$tmp"' EXIT
if [ ! -f .env ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    key=${line%%=*}
    case "$key" in
      SECRET_KEY|POSTGRES_PASSWORD|AGENT_TOKEN|MINIO_ROOT_PASSWORD|MINIO_APP_PASSWORD|BOOTSTRAP_TOKEN|KERNEL_API_KEY)
        line="$key=$(secret)" ;;
    esac
    printf '%s\n' "$line"
  done <"$template" >"$tmp"
  # Do not overwrite a concurrent installer's freshly generated secrets.
  ln "$tmp" .env
  echo "[install] generated .env with fresh secrets"
elif ! has_kernel_key; then
  key=$(secret)
  KEY="$key" awk '
    /^[[:space:]]*(export[[:space:]]+)?KERNEL_API_KEY[[:space:]]*=/ {next}
    {print}
    END {print "KERNEL_API_KEY=" ENVIRON["KEY"]}
  ' .env > "$tmp"
  mv "$tmp" .env
  echo "[install] generated missing kernel key"
fi
chmod 600 .env
