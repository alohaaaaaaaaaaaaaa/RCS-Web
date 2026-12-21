#!/bin/sh
# Generate a local CA and MinIO server certificate (TLS-only overlay).
# Never commit the generated certs.
set -eu
umask 077

DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
OUT="$DIR/certs"
mkdir -p "$OUT"
CERTS=$(mktemp -d "$OUT/.setup.XXXXXX")
trap 'rm -rf "$CERTS"' EXIT
trap 'exit 1' INT TERM
if [ -f "$OUT/public.crt" ] && { [ ! -f "$OUT/ca.crt" ] || [ ! -f "$OUT/ca.key" ]; }; then
  echo "Existing server certificate requires its original CA certificate and signing key" >&2
  exit 1
fi
if [ -f "$OUT/ca.crt" ] || [ -f "$OUT/ca.key" ]; then
  cp "$OUT/ca.crt" "$OUT/ca.key" "$CERTS/"
fi
if [ "${ROTATE:-0}" != "1" ] && [ -f "$OUT/public.crt" ]; then
  cp "$OUT/public.crt" "$OUT/private.key" "$CERTS/"
fi

if [ ! -f "$CERTS/ca.crt" ]; then
  openssl genrsa -out "$CERTS/ca.key" 2048
  openssl req -x509 -new -key "$CERTS/ca.key" -sha256 -days 3650 \
    -subj "/CN=RCS-MinIO-CA" -out "$CERTS/ca.crt"
fi

if [ ! -f "$CERTS/public.crt" ]; then
  openssl genrsa -out "$CERTS/private.key" 2048
  openssl req -new -key "$CERTS/private.key" -subj "/CN=minio" -out "$CERTS/server.csr"
  cat > "$CERTS/server.ext" <<EXT
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:minio,DNS:localhost,IP:127.0.0.1
EXT
  openssl x509 -req -in "$CERTS/server.csr" -CA "$CERTS/ca.crt" -CAkey "$CERTS/ca.key" \
    -CAcreateserial -out "$CERTS/public.crt" -days 3650 -sha256 -extfile "$CERTS/server.ext"
fi

chmod 644 "$CERTS/ca.crt" "$CERTS/public.crt"
chmod 600 "$CERTS/private.key" "$CERTS/ca.key"
openssl verify -CAfile "$CERTS/ca.crt" "$CERTS/public.crt" >/dev/null
for file in ca.crt ca.key public.crt private.key; do
  mv "$CERTS/$file" "$OUT/$file"
done
echo "MinIO TLS material ready: $OUT/{ca.crt,public.crt,private.key}"
