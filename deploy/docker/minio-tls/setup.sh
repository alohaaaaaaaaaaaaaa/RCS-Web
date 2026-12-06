#!/bin/sh
# Generate a local CA and MinIO server certificate (TLS-only overlay).
# Never commit the generated certs.
set -eu

DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
CERTS="$DIR/certs"
mkdir -p "$CERTS"

# ROTATE=1 re-issues the server cert while keeping the CA. Existing clients
# continue to trust it because the CA does not change.
if [ "${ROTATE:-0}" = "1" ]; then
  rm -f "$CERTS/public.crt" "$CERTS/private.key" "$CERTS/server.csr" "$CERTS/server.ext"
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

chmod 644 "$CERTS/ca.crt" "$CERTS/public.crt" "$CERTS/private.key" 2>/dev/null || true
chmod 600 "$CERTS/ca.key" 2>/dev/null || true
echo "MinIO TLS material ready: $CERTS/{ca.crt,public.crt,private.key}"
