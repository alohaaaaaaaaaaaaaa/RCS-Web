#!/bin/sh
# Generate a local CA, MQTT server certificate, password file and Java truststore.
# These files are development/production-bootstrap material and must not be committed.
set -eu
umask 077

USERNAME=${VDA_MQTT_USERNAME:-rcs}
: "${VDA_MQTT_PASSWORD:?Export VDA_MQTT_PASSWORD}"
: "${VDA_MQTT_TRUSTSTORE_PASSWORD:?Export VDA_MQTT_TRUSTSTORE_PASSWORD}"
case "$USERNAME" in
  *[!A-Za-z0-9_.-]*) echo "Use a simple MQTT account name" >&2; exit 1 ;;
esac
if [ "${#VDA_MQTT_PASSWORD}" -lt 16 ] || [ "${#VDA_MQTT_TRUSTSTORE_PASSWORD}" -lt 16 ]; then
  echo "Use separate random MQTT and keystore passwords of at least 16 characters" >&2
  exit 1
fi
case "$VDA_MQTT_PASSWORD$VDA_MQTT_TRUSTSTORE_PASSWORD" in
  *[!A-Za-z0-9_.~-]*) echo "Use URL-safe passwords, e.g. openssl rand -hex 32" >&2; exit 1 ;;
esac
if [ "$VDA_MQTT_PASSWORD" = "$VDA_MQTT_TRUSTSTORE_PASSWORD" ]; then
  echo "The broker and keystore need independent passwords" >&2
  exit 1
fi

DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
OUT="$DIR/certs"
mkdir -p "$OUT"
CERTS=$(mktemp -d "$OUT/.setup.XXXXXX")
trap 'rm -rf "$CERTS"' EXIT
trap 'exit 1' INT TERM
# Never delete the previous working credentials on generation failure.
if [ -f "$OUT/server.crt" ] && { [ ! -f "$OUT/ca.crt" ] || [ ! -f "$OUT/ca.key" ]; }; then
  echo "Existing server certificate requires its original CA certificate and signing key" >&2
  exit 1
fi
if [ -f "$OUT/ca.crt" ] || [ -f "$OUT/ca.key" ]; then
  cp "$OUT/ca.crt" "$OUT/ca.key" "$CERTS/"
fi
if [ "${ROTATE:-0}" != "1" ] && [ -f "$OUT/server.crt" ]; then
  cp "$OUT/server.crt" "$OUT/server.key" "$OUT/client.crt" "$OUT/client.key" \
    "$OUT/client.p12" "$OUT/truststore.p12" "$CERTS/"
fi

if [ ! -f "$CERTS/ca.crt" ]; then
  openssl genrsa -out "$CERTS/ca.key" 2048
  openssl req -x509 -new -key "$CERTS/ca.key" -sha256 -days 3650 \
    -subj "/CN=RCS-MQTT-CA" -out "$CERTS/ca.crt"
fi

if [ ! -f "$CERTS/server.crt" ]; then
  openssl genrsa -out "$CERTS/server.key" 2048
  openssl req -new -key "$CERTS/server.key" -subj "/CN=mqtt" -out "$CERTS/server.csr"
  cat > "$CERTS/server.ext" <<EXT
subjectAltName=DNS:mqtt,DNS:localhost,IP:127.0.0.1
EXT
  openssl x509 -req -in "$CERTS/server.csr" -CA "$CERTS/ca.crt" -CAkey "$CERTS/ca.key" \
    -CAcreateserial -out "$CERTS/server.crt" -days 3650 -sha256 -extfile "$CERTS/server.ext"
fi

if [ ! -f "$DIR/passwd" ]; then
  # Pass secrets through stdin, never argv. This helper cannot read the CA key.
  printf '%s:%s\n' "$USERNAME" "$VDA_MQTT_PASSWORD" | \
    docker run --rm -i --network none --entrypoint sh eclipse-mosquitto:2 -ec '
      umask 077
      cat > /tmp/passwd
      mosquitto_passwd -U /tmp/passwd >/dev/null
      cat /tmp/passwd
    ' > "$CERTS/passwd"
  grep -q '^[^:]*:[$]' "$CERTS/passwd" || { echo "Invalid password file" >&2; exit 1; }
fi

if [ ! -f "$CERTS/client.crt" ]; then
  openssl genrsa -out "$CERTS/client.key" 2048
  openssl req -new -key "$CERTS/client.key" -subj "/CN=rcs-vda-client" -out "$CERTS/client.csr"
  cat > "$CERTS/client.ext" <<EXT
extendedKeyUsage=clientAuth
EXT
  openssl x509 -req -in "$CERTS/client.csr" -CA "$CERTS/ca.crt" -CAkey "$CERTS/ca.key" \
    -CAcreateserial -out "$CERTS/client.crt" -days 3650 -sha256 -extfile "$CERTS/client.ext"
fi

if [ ! -f "$CERTS/client.p12" ]; then
  openssl pkcs12 -export -in "$CERTS/client.crt" -inkey "$CERTS/client.key" \
    -certfile "$CERTS/ca.crt" -out "$CERTS/client.p12" -name rcs-vda-client \
    -passout env:VDA_MQTT_TRUSTSTORE_PASSWORD
fi

if [ ! -f "$CERTS/truststore.p12" ]; then
  # Java truststores need a trusted-cert entry; plain `openssl pkcs12` can produce
  # an empty trust anchor set. Use local keytool when available, or the installed kernel image.
  if command -v keytool >/dev/null 2>&1 && keytool -help >/dev/null 2>&1; then
    keytool -importcert -noprompt -alias mqtt-ca -file "$CERTS/ca.crt" \
      -keystore "$CERTS/truststore.p12" -storetype PKCS12 -storepass:env VDA_MQTT_TRUSTSTORE_PASSWORD
  else
    mkdir -p "$CERTS/trust"
    cp "$CERTS/ca.crt" "$CERTS/trust/"
    docker run --rm --network none --user "$(id -u):$(id -g)" \
      -v "$CERTS/trust:/certs" -e VDA_MQTT_TRUSTSTORE_PASSWORD --entrypoint keytool \
      "${IMAGE_PREFIX:-rcs-web}/kernel:${IMAGE_TAG:-local}" \
      -importcert -noprompt -alias mqtt-ca -file /certs/ca.crt \
      -keystore /certs/truststore.p12 -storetype PKCS12 \
      -storepass:env VDA_MQTT_TRUSTSTORE_PASSWORD
    mv "$CERTS/trust/truststore.p12" "$CERTS/"
  fi
fi

openssl verify -CAfile "$CERTS/ca.crt" "$CERTS/server.crt" "$CERTS/client.crt" >/dev/null
if [ -f "$CERTS/passwd" ]; then mv "$CERTS/passwd" "$DIR/passwd"; fi
for file in ca.crt ca.key server.crt server.key client.crt client.key client.p12 truststore.p12; do
  mv "$CERTS/$file" "$OUT/$file"
done

# 私钥/口令只给需要读它的容器用户：
#   mosquitto (1883) 读 server.key / passwd；kernel (1001) 读 client.p12 / truststore.p12
chmod 644 "$OUT/ca.crt" "$OUT/server.crt" "$OUT/client.crt"
chmod 600 "$OUT/server.key" "$OUT/client.key" "$OUT/client.p12" "$OUT/truststore.p12" "$DIR/passwd"
chmod 600 "$OUT/ca.key"
if [ "$(id -u)" = "0" ]; then
  chown 1883:1883 "$DIR/passwd" "$OUT/server.key"
  chown 1001:1001 "$OUT/client.p12" "$OUT/truststore.p12"
else
  echo "WARNING: 未以 root 运行；请执行以下命令，否则容器读不到密钥：" >&2
  echo "  sudo chown 1883:1883 '$DIR/passwd' '$OUT/server.key'" >&2
  echo "  sudo chown 1001:1001 '$OUT/client.p12' '$OUT/truststore.p12'" >&2
fi
echo "secure MQTT material ready:"
echo "  username: $USERNAME"
echo "  files: $DIR/passwd $OUT/{ca.crt,server.crt,server.key,truststore.p12,client.crt,client.key,client.p12}"
