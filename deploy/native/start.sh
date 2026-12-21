#!/bin/sh
# RCS-Web 一键启动（Linux / WSL）：kernel + BFF（BFF 同时托管前端）
#
# 用法：
#   sh deploy/native/start.sh                    # 默认 :8000
#   PORT=8080 SKIP_KERNEL=1 sh deploy/native/start.sh
#
# 环境变量：
#   PORT            BFF 端口（默认 8000）
#   BIND            监听地址（默认 127.0.0.1）
#   SKIP_KERNEL=1   不启动 kernel（BFF 连外部 kernel）
#   KERNEL_PORT     kernel Web API 端口（默认 18080）
#   DATABASE_URL    数据库（默认 SQLite 于 backend/data/rcs-web.db）
#   SECRET_KEY      JWT 密钥（生产必填）
#   CENTER_URL      可选：中心地址（启用 Site Agent 心跳）
#
# 数据库初始化：
#   - SQLite（默认）：启动时自动建表（DB_AUTOCREATE=true；Alembic 基线是 PG 专用 SQL）
#   - PostgreSQL：自动执行 alembic upgrade head，再启动 BFF
set -e

REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
PORT=${PORT:-8000}
BIND=${BIND:-127.0.0.1}
KERNEL_PORT=${KERNEL_PORT:-18080}
DATA_DIR=${DATA_DIR:-$REPO_ROOT/backend/data}
mkdir -p "$DATA_DIR"

if [ -z "$SKIP_KERNEL" ] && [ "${MODE:-site}" = site ]; then
  sh "$REPO_ROOT/deploy/native/kernel-run.sh"
fi

# 前端产物
if [ ! -f "$REPO_ROOT/web/dist/index.html" ]; then
  echo "[start] 未找到 web/dist，尝试构建（需 pnpm）..."
  (cd "$REPO_ROOT/web" && pnpm install --frozen-lockfile && pnpm build)
fi

export DATABASE_URL=${DATABASE_URL:-sqlite+aiosqlite:///$DATA_DIR/rcs-web.db}
export KERNEL_BASE_URL=${KERNEL_BASE_URL:-http://127.0.0.1:$KERNEL_PORT/v1}
# 由进程环境或 backend/.env 提供持久化密钥，启动时由 BFF 校验。
export VDA_MQTT_HOST=${VDA_MQTT_HOST:-127.0.0.1}
export LOG_LEVEL=${LOG_LEVEL:-INFO}

case "$DATABASE_URL" in
  sqlite*)
    export DB_AUTOCREATE=${DB_AUTOCREATE:-true}
    echo "[start] SQLite: DB_AUTOCREATE=$DB_AUTOCREATE (Alembic 基线仅支持 PostgreSQL)"
    ;;
  *)
    export DB_AUTOCREATE=${DB_AUTOCREATE:-false}
    echo "[start] running alembic upgrade head ..."
    cd "$REPO_ROOT/backend"
    if command -v uv >/dev/null 2>&1; then
      uv run alembic upgrade head
    elif [ -x "$REPO_ROOT/backend/.venv/bin/alembic" ]; then
      .venv/bin/alembic upgrade head
    else
      echo "[start] ERROR: 需要 uv（或已 uv sync 的 backend/.venv）才能跑迁移" >&2
      exit 1
    fi
    ;;
esac

echo "[start] BFF on $BIND:$PORT"
cd "$REPO_ROOT/backend"
if command -v uv >/dev/null 2>&1; then
  exec uv run uvicorn app.main:app --host "$BIND" --port "$PORT" --no-proxy-headers --no-access-log
fi
if [ -x "$REPO_ROOT/backend/.venv/bin/uvicorn" ]; then
  exec .venv/bin/uvicorn app.main:app --host "$BIND" --port "$PORT" --no-proxy-headers --no-access-log
fi
echo "[start] ERROR: 需要 uv（或已 uv sync 的 backend/.venv）才能启动 BFF" >&2
exit 1
