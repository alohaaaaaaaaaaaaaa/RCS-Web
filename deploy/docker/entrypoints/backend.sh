#!/bin/sh
# BFF 容器入口：等 db → 等 kernel → alembic 迁移 → uvicorn
set -e

# Render provides a database connection string and the internal host:port pair.
case "${DATABASE_URL:-}" in
  postgres://*|postgresql://*) export DATABASE_URL="postgresql+asyncpg://${DATABASE_URL#*://}" ;;
esac
if [ -n "${KERNEL_HOSTPORT:-}" ] && [ -z "${KERNEL_BASE_URL:-}" ]; then
  export KERNEL_BASE_URL="http://$KERNEL_HOSTPORT/v1"
fi

# 1) 等 PostgreSQL（asyncpg 已在 venv）
echo "[backend] waiting for database..."
python - <<'EOF'
import asyncio
import os
import sys

import asyncpg

url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")


async def main() -> int:
    for i in range(60):
        try:
            conn = await asyncpg.connect(url)
            await conn.close()
            return 0
        except Exception:  # noqa: BLE001
            await asyncio.sleep(2)
    return 1


sys.exit(asyncio.run(main()))
EOF

# 2) 等 kernel（site 模式；center 模式没有 kernel，直接跳过）
if [ "${MODE:-site}" = "site" ]; then
  KERNEL_URL="${KERNEL_BASE_URL:-http://kernel:55200/v1}"
  echo "[backend] waiting for kernel at $KERNEL_URL ..."
  export KERNEL_URL
  python - <<'EOF'
import os
import sys
import time
import urllib.request

headers = {}
if key := os.environ.get("KERNEL_API_KEY"):
    headers["X-Api-Access-Key"] = key
probe = urllib.request.Request(os.environ["KERNEL_URL"] + "/kernel/version", headers=headers)
for i in range(90):
    try:
        with urllib.request.urlopen(probe, timeout=3):
            sys.exit(0)
    except Exception:  # noqa: BLE001
        time.sleep(2)
sys.exit(1)
EOF
else
  echo "[backend] MODE=$MODE: skipping kernel wait"
fi

# 3) 数据库迁移（幂等；生产 schema 只走 Alembic，ADR-002）
echo "[backend] running alembic upgrade..."
cd /app
alembic upgrade head

# 4) 启动
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-proxy-headers --no-access-log
