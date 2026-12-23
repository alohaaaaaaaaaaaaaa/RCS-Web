#!/bin/sh
# openTCS kernel 启动器（产品化：不覆盖已有模型，可重复启动）
#
# 环境变量：
#   OPENTCS_DIST  kernel 发行版目录（installDist 产物，含 startKernel.sh/lib/config）
#   KERNEL_HOME   运行目录（默认 $HOME/rcs-web/kernel；首次自动初始化）
#   KERNEL_PORT   Web API 端口（默认 18080）
#   SEED_MODEL    首次初始化用的地图 XML（默认采用去除示例车辆的 Demo-01）
#   OPENTCS_AUTO_ENABLE_DRIVERS / OPENTCS_AUTO_PARK / OPENTCS_AUTO_RECHARGE
#                 启动驱动默认开启，空闲停车和充电默认关闭
#   BRIDGE_JAR    可选：桥接适配器 jar 路径（放到 lib/openTCS-extensions/）
set -e
umask 077

REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
DIST=${OPENTCS_DIST:-$REPO_ROOT/kernel}
HOME_DIR=${KERNEL_HOME:-$HOME/rcs-web/kernel}
PORT=${KERNEL_PORT:-18080}
SEED_DIR="$REPO_ROOT/deploy/kernel/seed"
JAR=${BRIDGE_JAR:-}
AUTO_DRIVERS=${OPENTCS_AUTO_ENABLE_DRIVERS:-true}
AUTO_PARK=${OPENTCS_AUTO_PARK:-false}
AUTO_RECHARGE=${OPENTCS_AUTO_RECHARGE:-false}
for setting in "$AUTO_DRIVERS" "$AUTO_PARK" "$AUTO_RECHARGE"; do
  case "$setting" in true|false) ;; *) echo "Expected true or false for kernel flags" >&2; exit 1 ;; esac
done

if [ ! -d "$DIST/lib" ]; then
  echo "ERROR: OPENTCS_DIST 无效: $DIST（需先构建 kernel 发行版）" >&2
  exit 1
fi
require_java_tool() {
  major=$("$1" --version 2>/dev/null | awk '/^(openjdk|java|javac|jar) [0-9]/ {print int($2); exit}')
  if [ "${major:-0}" -lt 21 ]; then
    echo "ERROR: $1 不可用或版本过低。$2" >&2
    exit 1
  fi
}
require_java_tool java "运行内核需要 Java 21 或更高版本。"

# Check the libraries that will actually be loaded before stopping an existing service.
lib="$DIST/lib"
if [ -d "$HOME_DIR/lib" ]; then lib="$HOME_DIR/lib"; fi
[ -f "$lib/opentcs-strategies-default-7.5.0.jar" ] || {
  echo "ERROR: 调度扩展需要 openTCS 7.5.0 默认调度策略，检查 $lib" >&2
  exit 1
}
# Only use the package builder's artifact. An imported kernel may carry an old extension.
dispatch="$REPO_ROOT/kernel-extension/packaged/rcs-dispatch.jar"
if [ ! -s "$dispatch" ]; then
  for tool in javac jar; do
    require_java_tool "$tool" "从源码启动需要完整的 JDK 21 或更高版本，也可使用含内核的原生安装包。"
  done
  extension=$(mktemp -d)
  trap 'rm -rf "$extension"' EXIT
  dispatch="$extension/rcs-dispatch.jar"
  sh "$REPO_ROOT/kernel-extension/build.sh" "$lib" "$dispatch"
fi

# 已有实例：先停（仅停本目录 pid，避免误杀其它 kernel）
if [ -f "$HOME_DIR/kernel.pid" ]; then
  OLD=$(cat "$HOME_DIR/kernel.pid" 2>/dev/null || true)
  if [ -n "$OLD" ] && kill -0 "$OLD" 2>/dev/null; then
    echo "[kernel] stopping old instance (pid=$OLD)"
    kill "$OLD" 2>/dev/null || true
    for _ in $(seq 1 30); do kill -0 "$OLD" 2>/dev/null || break; sleep 1; done
    kill -9 "$OLD" 2>/dev/null || true
  fi
fi

# 首次初始化运行目录（之后复用，保留 data/model.xml）
if [ ! -d "$HOME_DIR/lib" ]; then
  echo "[kernel] initializing $HOME_DIR from $DIST"
  mkdir -p "$HOME_DIR/config"
  mkdir -p "$HOME_DIR/lib"
  for entry in "$DIST/lib/"*; do
    [ "${entry##*/}" = rcs-dispatch.jar ] || cp -a "$entry" "$HOME_DIR/lib/"
  done
  if [ -f "$DIST/config/opentcs-kernel-defaults-baseline.properties" ]; then
    cp "$DIST/config/opentcs-kernel-defaults-baseline.properties" "$HOME_DIR/config/"
  fi
fi
mkdir -p "$HOME_DIR/data" "$HOME_DIR/log" "$HOME_DIR/lib/openTCS-extensions"

# 配置模板（每次同步，保证配置随版本更新）
cp "$REPO_ROOT/deploy/kernel/config/opentcs-kernel.properties" "$HOME_DIR/config/"
cp "$REPO_ROOT/deploy/kernel/config/logging.config" "$HOME_DIR/config/"
# 端口/版本覆盖（幂等：先删旧行再追加）
grep -v -E '^(servicewebapi\.(bindAddress|bindPort|accessKey|v8\.enable)|kernelapp\.autoEnable(Peripheral)?DriversOnStartup|defaultdispatcher\.(park|recharge)IdleVehicles)=' "$HOME_DIR/config/opentcs-kernel.properties" \
  > "$HOME_DIR/config/opentcs-kernel.properties.tmp"
mv "$HOME_DIR/config/opentcs-kernel.properties.tmp" "$HOME_DIR/config/opentcs-kernel.properties"
{
  echo "servicewebapi.bindAddress=127.0.0.1"
  echo "servicewebapi.bindPort=$PORT"
  if [ -n "${KERNEL_API_KEY:-}" ]; then
    printf 'servicewebapi.accessKey=%s\n' "$KERNEL_API_KEY"
  fi
  echo "kernelapp.autoEnableDriversOnStartup=$AUTO_DRIVERS"
  echo "kernelapp.autoEnablePeripheralDriversOnStartup=$AUTO_DRIVERS"
  echo "defaultdispatcher.parkIdleVehicles=$AUTO_PARK"
  echo "defaultdispatcher.rechargeIdleVehicles=$AUTO_RECHARGE"
  echo "servicewebapi.v8.enable=false"
} >> "$HOME_DIR/config/opentcs-kernel.properties"

# 桥接适配器（可选）
if [ -f "$JAR" ]; then cp "$JAR" "$HOME_DIR/lib/openTCS-extensions/"; fi
target="$HOME_DIR/lib/openTCS-extensions/rcs-dispatch.jar"
cp "$dispatch" "$target.tmp"
mv -f "$target.tmp" "$target"

# 首次种子模型（不覆盖已有）
if [ ! -e "$HOME_DIR/data/model.xml" ]; then
  if [ -n "${SEED_MODEL:-}" ]; then
    echo "[kernel] seeding model from $SEED_MODEL"
    cp "$SEED_MODEL" "$HOME_DIR/data/model.xml.tmp"
  else
    echo "[kernel] seeding Demo-01 without vehicles"
    sed -f "$SEED_DIR/site-model.sed" "$SEED_DIR/Demo-01.xml" > "$HOME_DIR/data/model.xml.tmp"
  fi
  mv "$HOME_DIR/data/model.xml.tmp" "$HOME_DIR/data/model.xml"
fi

cd "$HOME_DIR"
nohup java -enableassertions \
  -Dopentcs.base=. -Dopentcs.home=. \
  -Dopentcs.configuration.provider=gestalt \
  -Dopentcs.configuration.reload.interval=10000 \
  -Djava.util.logging.config.file=./config/logging.config \
  -XX:-OmitStackTraceInFastThrow \
  -classpath "./lib/openTCS-extensions/rcs-dispatch.jar:./lib/*:./lib/openTCS-extensions/*" \
  org.opentcs.kernel.RunKernel > "$HOME_DIR/kernel.log" 2>&1 &
echo $! > "$HOME_DIR/kernel.pid"

# 等待端口就绪（curl 优先；/dev/tcp 在部分容器/WSL 下不可靠）
i=0
while [ $i -lt 120 ]; do
  if command -v curl >/dev/null 2>&1; then
    curl -fsS -m 2 -H "X-Api-Access-Key: ${KERNEL_API_KEY:-}" \
      "http://127.0.0.1:$PORT/v1/kernel/version" >/dev/null 2>&1 &&
      curl -fsS -m 2 -H "X-Api-Access-Key: ${KERNEL_API_KEY:-}" \
        "http://127.0.0.1:${RCS_ADMISSION_PORT:-55201}/v1/admission" >/dev/null 2>&1 && break
  elif (exec 3<>/dev/tcp/127.0.0.1/$PORT) 2>/dev/null; then
    exec 3>&- 3<&-
    break
  fi
  i=$((i + 1)); sleep 1
done
if [ $i -ge 120 ]; then echo "ERROR: kernel 未在 120s 内就绪，见 $HOME_DIR/kernel.log" >&2; exit 1; fi
echo "[kernel] up on :$PORT (pid=$(cat "$HOME_DIR/kernel.pid"), home=$HOME_DIR)"
