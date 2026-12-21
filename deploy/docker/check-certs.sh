#!/bin/sh
# Check TLS material expiry. Exit 1 if any known certificate expires soon.
set -eu

cd "$(dirname "$0")"
WARN_DAYS=${CERT_WARN_DAYS:-30}
failed=0

check() {
  label=$1
  file=$2
  if [ ! -f "$file" ]; then
    echo "MISSING  $label ($file)"
    failed=1
    return
  fi
  end=$(openssl x509 -enddate -noout -in "$file" | cut -d= -f2-)
  if openssl x509 -checkend $((WARN_DAYS * 86400)) -noout -in "$file" >/dev/null 2>&1; then
    echo "OK       $label  expires $end"
  else
    echo "EXPIRING $label  expires $end (<= ${WARN_DAYS}d)"
    failed=1
  fi
}

if [ -f minio-tls/certs/public.crt ] || [ -f minio-tls/certs/ca.crt ]; then
  check "MinIO CA" minio-tls/certs/ca.crt
  check "MinIO server" minio-tls/certs/public.crt
else
  echo "SKIP     MinIO TLS not configured"
fi
if [ -f mqtt-secure/certs/server.crt ] || [ -f mqtt-secure/certs/ca.crt ]; then
  check "MQTT CA" mqtt-secure/certs/ca.crt
  check "MQTT server" mqtt-secure/certs/server.crt
  check "MQTT client" mqtt-secure/certs/client.crt
else
  echo "SKIP     MQTT TLS not configured"
fi
if [ -n "${WEB_TLS_CERT:-}" ]; then
  check "Web TLS" "$WEB_TLS_CERT"
fi

exit "$failed"
