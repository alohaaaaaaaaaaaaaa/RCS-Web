#!/bin/sh
# kernel 容器入口：镜像内固定 base 配置 → 注入端口/MQTT → 前台运行官方 RunKernel
# 与 deploy/native/kernel-run.sh 同一套启动参数；容器文件系统可重复启动（幂等覆盖）。
set -eu
umask 077

HOME_DIR=/opt/opentcs-kernel
PORT="${OPENTCS_KERNEL_BIND_PORT:-55200}"
MQTT_HOST="${OPENTCS_KERNEL_MQTT_HOST:-mqtt}"
MQTT_PORT="${OPENTCS_KERNEL_MQTT_PORT:-1883}"
VDA_CLIENT_ID="${OPENTCS_KERNEL_VDA_CLIENT_ID:-opentcs-vda5050-kernel}"
MQTT_USERNAME="${OPENTCS_KERNEL_MQTT_USERNAME:-}"
MQTT_PASSWORD="${OPENTCS_KERNEL_MQTT_PASSWORD:-}"
MQTT_ENCRYPTED="${OPENTCS_KERNEL_MQTT_ENCRYPTED:-false}"
MQTT_TRUSTSTORE="${OPENTCS_KERNEL_MQTT_TRUSTSTORE:-}"
MQTT_TRUSTSTORE_PASSWORD="${OPENTCS_KERNEL_MQTT_TRUSTSTORE_PASSWORD:-}"
MQTT_KEYSTORE="${OPENTCS_KERNEL_MQTT_KEYSTORE:-}"
MQTT_KEYSTORE_PASSWORD="${OPENTCS_KERNEL_MQTT_KEYSTORE_PASSWORD:-}"

cd "$HOME_DIR"
if [ "${RCS_ADMISSION_BIND:-127.0.0.1}" != 127.0.0.1 ] && [ -z "${KERNEL_API_KEY:-}" ]; then
  echo "KERNEL_API_KEY is required. Run install.sh or set a random key in .env." >&2
  exit 1
fi
if [ "${RCS_ADMISSION_PORT:-55201}" = "$PORT" ]; then
  echo "RCS_ADMISSION_PORT must differ from the kernel Web API port" >&2
  exit 1
fi
[ -s lib/openTCS-extensions/rcs-dispatch.jar ] || {
  echo "Missing RCS dispatch extension" >&2
  exit 1
}

# Existing deployments may omit the switches. Only demos default to idle movement.
DEMO=${RCS_DEMO:-false}
AUTO_DRIVERS=${OPENTCS_AUTO_ENABLE_DRIVERS:-true}
AUTO_PARK=${OPENTCS_AUTO_PARK:-$DEMO}
AUTO_RECHARGE=${OPENTCS_AUTO_RECHARGE:-$DEMO}
for setting in "$DEMO" "$AUTO_DRIVERS" "$AUTO_PARK" "$AUTO_RECHARGE" "$MQTT_ENCRYPTED"; do
  case "$setting" in true|false) ;; *) echo "Expected true or false for kernel flags" >&2; exit 1 ;; esac
done
if [ ! -e data/model.xml ]; then
  if [ "$DEMO" = true ]; then
    seed=Demo-01.xml
  else
    case "${OPENTCS_SEED_MODEL:-sample}" in
      sample) seed=Site.xml ;;
      empty) seed=Empty.xml ;;
      *) echo "OPENTCS_SEED_MODEL must be sample or empty" >&2; exit 1 ;;
    esac
  fi
  cp "seed/$seed" data/model.xml.tmp
  mv data/model.xml.tmp data/model.xml
fi

# 端口/MQTT 覆盖（幂等：先删旧键再追加；配置即胶水，不改源码）
CONF="$HOME_DIR/config/opentcs-kernel.properties"
grep -v -E '^(servicewebapi\.(bindPort|v8\.enable|accessKey)|kernelapp\.autoEnable(Peripheral)?DriversOnStartup|defaultdispatcher\.(park|recharge)IdleVehicles)=' "$CONF" > "$CONF.tmp"
grep -v -E '^commadapter\.vehicle\.vda5050\.mqtt\.(brokerHost|brokerPort|clientId|username|password|connectionEncrypted)=' "$CONF.tmp" > "$CONF.tmp2"
mv "$CONF.tmp2" "$CONF.tmp"
cat >> "$CONF.tmp" <<EOF
servicewebapi.bindPort=${PORT}
servicewebapi.v8.enable=false
kernelapp.autoEnableDriversOnStartup=${AUTO_DRIVERS}
kernelapp.autoEnablePeripheralDriversOnStartup=${AUTO_DRIVERS}
defaultdispatcher.parkIdleVehicles=${AUTO_PARK}
defaultdispatcher.rechargeIdleVehicles=${AUTO_RECHARGE}
commadapter.vehicle.vda5050.mqtt.brokerHost=${MQTT_HOST}
commadapter.vehicle.vda5050.mqtt.brokerPort=${MQTT_PORT}
commadapter.vehicle.vda5050.mqtt.clientId=${VDA_CLIENT_ID}
commadapter.vehicle.vda5050.mqtt.connectionEncrypted=${MQTT_ENCRYPTED}
commadapter.vehicle.vda5050.mqtt.username=${MQTT_USERNAME}
commadapter.vehicle.vda5050.mqtt.password=${MQTT_PASSWORD}
EOF
# 内核 Web API 和调度准入共用站点密钥。
if [ -n "${KERNEL_API_KEY:-}" ]; then
  printf 'servicewebapi.accessKey=%s\n' "$KERNEL_API_KEY" >> "$CONF.tmp"
fi
chmod 600 "$CONF.tmp"
mv "$CONF.tmp" "$CONF"

# Keep PKCS12 passwords out of process listings. This directory is private to
# the kernel container. Truncate on every startup, including after disabling TLS.
TLS_ARGS="$HOME_DIR/config/rcs-ssl.args"
: > "$TLS_ARGS"
chmod 600 "$TLS_ARGS"
write_ssl_property() {
  case "$2" in
    *'
'*|*"$(printf '\r')"*) echo "Invalid multiline TLS property: $1" >&2; exit 1 ;;
  esac
  # Java @argfile syntax accepts escaped double quotes and backslashes.
  escaped=$(printf '%s' "$2" | sed 's/[\\"]/\\&/g')
  printf '"-Djavax.net.ssl.%s=%s"\n' "$1" "$escaped" >> "$TLS_ARGS"
}
configure_store() {
  [ -n "$2" ] || return 0
  [ -r "$2" ] || { echo "Unreadable TLS $1" >&2; exit 1; }
  [ -n "$3" ] || { echo "Missing TLS ${1}Password" >&2; exit 1; }
  write_ssl_property "$1" "$2"
  write_ssl_property "${1}Password" "$3"
  write_ssl_property "${1}Type" PKCS12
}
if [ "$MQTT_ENCRYPTED" = true ]; then
  configure_store trustStore "$MQTT_TRUSTSTORE" "$MQTT_TRUSTSTORE_PASSWORD"
  configure_store keyStore "$MQTT_KEYSTORE" "$MQTT_KEYSTORE_PASSWORD"
fi

# Temurin on musl otherwise re-execs itself with expanded @argfile values.
if [ -f /etc/alpine-release ] && [ -n "${JAVA_HOME:-}" ]; then
  export LD_LIBRARY_PATH="$JAVA_HOME/lib/server:$JAVA_HOME/lib:$JAVA_HOME/../lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
exec java "-Xmx${OPENTCS_KERNEL_XMX:-512m}" "@$TLS_ARGS" -enableassertions \
  -Dopentcs.base=. -Dopentcs.home=. \
  -Dopentcs.configuration.provider=gestalt \
  -Dopentcs.configuration.reload.interval=10000 \
  -Djava.util.logging.config.file=./config/logging.config \
  -XX:-OmitStackTraceInFastThrow \
  -classpath "./lib/*:./lib/openTCS-extensions/*" \
  org.opentcs.kernel.RunKernel
