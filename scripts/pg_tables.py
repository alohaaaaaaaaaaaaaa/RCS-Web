"""检查 PostgreSQL 中已建表（备份/恢复验证用）。"""

import asyncio
import sys

import asyncpg

DSN = sys.argv[1] if len(sys.argv) > 1 else "postgresql://opentcs:opentcs@127.0.0.1:55432/opentcs"


async def main() -> None:
    conn = await asyncpg.connect(DSN)
    rows = await conn.fetch(
        "select tablename from pg_tables where schemaname='public' order by 1"
    )
    print(f"{len(rows)} tables:", ", ".join(r["tablename"] for r in rows))
    await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
