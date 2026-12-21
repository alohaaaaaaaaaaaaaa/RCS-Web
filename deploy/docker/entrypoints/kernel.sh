#!/bin/sh
# kernel 容器入口：镜像内固定 base 配置 → 注入端口/MQTT → 前台运行官方 RunKernel
# 与 deploy/native/kernel-run.sh 同一套启动参数；容器文件系统可重复启动（幂等覆盖）。
set -e

HOME_DIR=/opt/opentcs-kernel
PORT="${OPENTCS_KERNEL_BIND_PORT:-55200}"
MQTT_HOST="${OPENTCS_KERNEL_MQTT_HOST:-mqtt}"
MQTT_PORT="${OPENTCS_KERNEL_MQTT_PORT:-1883}"
VDA_CLIENT_ID="${OPENTCS_KERNEL_VDA_CLIENT_ID:-opentcs-vda5050-kernel}"
MQTT_USERNAME="${OPENTCS_KERNEL_MQTT_USERNAME:-}"
MQTT_PASSWORD="${OPENTCS_KERNEL_MQTT_PASSWORD:-}"
MQTT_ENCRYPTED="${OPENTCS_KERNEL_MQTT_ENCRYPTED:-false}"
MQTT_TRUSTSTORE="${OPENTCS_KERNEL_MQTT_TRUSTSTORE:-}"
MQTT_TRUSTSTORE_PASSWORD="${OPENTCS_KERNEL_MQTT_TRUSTSTORE_PASSWORD:-changeit}"
MQTT_KEYSTORE="${OPENTCS_KERNEL_MQTT_KEYSTORE:-}"
MQTT_KEYSTORE_PASSWORD="${OPENTCS_KERNEL_MQTT_KEYSTORE_PASSWORD:-changeit}"

cd "$HOME_DIR"

# 端口/MQTT 覆盖（幂等：先删旧键再追加；配置即胶水，不改源码）
CONF="$HOME_DIR/config/opentcs-kernel.properties"
grep -v -E '^servicewebapi\.(bindPort|v8\.enable|accessKey)=' "$CONF" > "$CONF.tmp"
grep -v -E '^commadapter\.vehicle\.vda5050\.mqtt\.(brokerHost|brokerPort|clientId|username|password|connectionEncrypted)=' "$CONF.tmp" > "$CONF.tmp2"
mv "$CONF.tmp2" "$CONF.tmp"
cat >> "$CONF.tmp" <<EOF
servicewebapi.bindPort=${PORT}
servicewebapi.v8.enable=false
commadapter.vehicle.vda5050.mqtt.brokerHost=${MQTT_HOST}
commadapter.vehicle.vda5050.mqtt.brokerPort=${MQTT_PORT}
commadapter.vehicle.vda5050.mqtt.clientId=${VDA_CLIENT_ID}
commadapter.vehicle.vda5050.mqtt.connectionEncrypted=${MQTT_ENCRYPTED}
commadapter.vehicle.vda5050.mqtt.username=${MQTT_USERNAME}
commadapter.vehicle.vda5050.mqtt.password=${MQTT_PASSWORD}
EOF
# 可选：BFF 与 kernel 共享的 Web API 访问密钥（两边都配 KERNEL_API_KEY 才启用）
if [ -n "${KERNEL_API_KEY:-}" ]; then
  echo "servicewebapi.accessKey=${KERNEL_API_KEY}" >> "$CONF.tmp"
fi
mv "$CONF.tmp" "$CONF"

JAVA_OPTS="-Xmx${OPENTCS_KERNEL_XMX:-512m}"
if [ "${MQTT_ENCRYPTED}" = "true" ] && [ -n "${MQTT_TRUSTSTORE}" ]; then
  JAVA_OPTS="-Djavax.net.ssl.trustStore=${MQTT_TRUSTSTORE} -Djavax.net.ssl.trustStorePassword=${MQTT_TRUSTSTORE_PASSWORD} -Djavax.net.ssl.trustStoreType=PKCS12"
fi
if [ "${MQTT_ENCRYPTED}" = "true" ] && [ -n "${MQTT_KEYSTORE}" ]; then
  JAVA_OPTS="${JAVA_OPTS} -Djavax.net.ssl.keyStore=${MQTT_KEYSTORE} -Djavax.net.ssl.keyStorePassword=${MQTT_KEYSTORE_PASSWORD} -Djavax.net.ssl.keyStoreType=PKCS12"
fi

exec java ${JAVA_OPTS} -enableassertions \
  -Dopentcs.base=. -Dopentcs.home=. \
  -Dopentcs.configuration.provider=gestalt \
  -Dopentcs.configuration.reload.interval=10000 \
  -Djava.util.logging.config.file=./config/logging.config \
  -XX:-OmitStackTraceInFastThrow \
  -classpath "./lib/*:./lib/openTCS-extensions/*" \
  org.opentcs.kernel.RunKernel
