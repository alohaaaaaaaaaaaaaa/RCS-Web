#!/bin/sh
# Generate a local CA, MQTT server certificate, password file and Java truststore.
# These files are development/production-bootstrap material and must not be committed.
set -eu

DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
CERTS="$DIR/certs"
mkdir -p "$CERTS"

# ROTATE=1 rotates server/client certs but keeps the CA and passwords.
if [ "${ROTATE:-0}" = "1" ]; then
  rm -f "$CERTS/server.crt" "$CERTS/server.key" "$CERTS/server.csr" "$CERTS/server.ext" \
    "$CERTS/client.crt" "$CERTS/client.key" "$CERTS/client.csr" "$CERTS/client.ext" \
    "$CERTS/client.p12" "$CERTS/truststore.p12"
fi
USERNAME=${VDA_MQTT_USERNAME:-rcs}
PASSWORD=${VDA_MQTT_PASSWORD:-change-me}
TRUST_PASS=${VDA_MQTT_TRUSTSTORE_PASSWORD:-changeit}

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
  docker run --rm -v "$DIR:/work" eclipse-mosquitto:2 \
    mosquitto_passwd -c -b /work/passwd "$USERNAME" "$PASSWORD"
fi

if [ ! -f "$CERTS/client.crt" ]; then
  openssl genrsa -out "$CERTS/client.key" 2048
  openssl req -new -key "$CERTS/client.key" -subj "/CN=rcs-vda-client" -out "$CERTS/client.csr"
  cat > "$CERTS/client.ext" <<EXT
extendedKeyUsage=clientAuth
EXT
  openssl x509 -req -in "$CERTS/client.csr" -CA "$CERTS/ca.crt" -CAkey "$CERTS/ca.key"     -CAcreateserial -out "$CERTS/client.crt" -days 3650 -sha256 -extfile "$CERTS/client.ext"
fi

if [ ! -f "$CERTS/client.p12" ]; then
  openssl pkcs12 -export -in "$CERTS/client.crt" -inkey "$CERTS/client.key" \
    -certfile "$CERTS/ca.crt" -out "$CERTS/client.p12" -name rcs-vda-client \
    -passout "pass:$TRUST_PASS"
fi

if [ ! -f "$CERTS/truststore.p12" ]; then
  # Java truststores need a trusted-cert entry; plain `openssl pkcs12` can produce
  # an empty trust anchor set. Prefer keytool from the kernel image.
  if command -v keytool >/dev/null 2>&1; then
    keytool -importcert -noprompt -alias mqtt-ca -file "$CERTS/ca.crt" \
      -keystore "$CERTS/truststore.p12" -storetype PKCS12 -storepass "$TRUST_PASS"
  else
    docker run --rm -v "$CERTS:/certs" --entrypoint /opt/java/openjdk/bin/keytool \
      "${IMAGE_PREFIX:-rcs-web}/kernel:${IMAGE_TAG:-latest}" -importcert -noprompt -alias mqtt-ca -file /certs/ca.crt \
      -keystore /certs/truststore.p12 -storetype PKCS12 -storepass "$TRUST_PASS"
  fi
fi

# 私钥/口令只给需要读它的容器用户：
#   mosquitto (1883) 读 server.key / passwd；kernel (1001) 读 client.p12 / truststore.p12
chmod 644 "$CERTS/ca.crt" "$CERTS/server.crt" "$CERTS/client.crt" 2>/dev/null || true
chmod 600 "$CERTS/server.key" "$CERTS/client.key" "$CERTS/client.p12" "$CERTS/truststore.p12" "$DIR/passwd" 2>/dev/null || true
chmod 600 "$CERTS/ca.key" 2>/dev/null || true
if [ "$(id -u)" = "0" ]; then
  chown 1883:1883 "$DIR/passwd" "$CERTS/server.key" 2>/dev/null || true
  chown 1001:1001 "$CERTS/client.p12" "$CERTS/truststore.p12" 2>/dev/null || true
else
  echo "WARNING: 未以 root 运行；请执行以下命令，否则容器读不到密钥：" >&2
  echo "  sudo chown 1883:1883 '$DIR/passwd' '$CERTS/server.key'" >&2
  echo "  sudo chown 1001:1001 '$CERTS/client.p12' '$CERTS/truststore.p12'" >&2
fi
echo "secure MQTT material ready:"
echo "  username: $USERNAME"
echo "  password: $PASSWORD"
echo "  truststore password: $TRUST_PASS"
echo "  files: $DIR/passwd $CERTS/{ca.crt,server.crt,server.key,truststore.p12,client.crt,client.key,client.p12}"
