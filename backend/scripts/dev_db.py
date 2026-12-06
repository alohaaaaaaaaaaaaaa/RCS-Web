"""开发库维护：检查模型与 SQLite 库的列漂移，并按需重置/补列。

生产库用 Alembic（PostgreSQL）；SQLite 仅开发用，由本工具保证与模型一致。

用法：
  uv run python scripts/dev_db.py check     # 只检查，打印漂移
  uv run python scripts/dev_db.py fix       # 对已有库补列（保留数据）
  uv run python scripts/dev_db.py reset     # 删库重建（丢数据）
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
DB_PATH = BACKEND / "dev.db"

sys.path.insert(0, str(BACKEND))

from app.adapters.persistence.models import Base  # noqa: E402


def expected_columns() -> dict[str, dict[str, str]]:
    """从 ORM 模型推导 (表 -> 列 -> 类型)。"""
    from sqlalchemy.dialects import sqlite

    result: dict[str, dict[str, str]] = {}
    for table in Base.metadata.sorted_tables:
        cols: dict[str, str] = {}
        for col in table.columns:
            try:
                sql_type = col.type.compile(dialect=sqlite.dialect())
            except Exception:  # noqa: BLE001
                sql_type = "TEXT"
            cols[col.name] = sql_type
        result[table.name] = cols
    return result


def actual(db: Path) -> dict[str, dict[str, str]]:
    conn = sqlite3.connect(db)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "select name from sqlite_master where type='table' and name not like 'sqlite_%'"
            )
        ]
        out: dict[str, dict[str, str]] = {}
        for t in tables:
            out[t] = {r[1]: r[2] for r in conn.execute(f'pragma table_info("{t}")')}
        return out
    finally:
        conn.close()


def diff() -> list[str]:
    if not DB_PATH.exists():
        return [f"数据库不存在: {DB_PATH}"]
    exp, act = expected_columns(), actual(DB_PATH)
    problems: list[str] = []
    for table, cols in exp.items():
        if table not in act:
            problems.append(f"缺表: {table}")
            continue
        for col in cols:
            if col not in act[table]:
                problems.append(f"缺列: {table}.{col}")
    return problems


def fix_columns(problems: list[str]) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        for p in problems:
            if not p.startswith("缺列: "):
                continue
            _, rest = p.split(": ", 1)
            table, col = rest.split(".", 1)
            sql_type = expected_columns()[table][col]
            default = ""
            if sql_type.upper().startswith(("INTEGER", "REAL", "NUMERIC")):
                default = " NOT NULL DEFAULT 0"
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {sql_type}{default}')
            print(f"added {table}.{col} {sql_type}")
        conn.commit()
    finally:
        conn.close()


async def recreate() -> None:
    from app.core.db import engine

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    print(f"recreated schema in {DB_PATH}")


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "reset":
        DB_PATH.unlink(missing_ok=True)
        asyncio.run(recreate())
        return 0
    problems = diff()
    if not problems:
        print("OK: dev 库与模型一致")
        return 0
    print("发现漂移:")
    for p in problems:
        print("  -", p)
    if cmd == "fix":
        fix_columns(problems)
        remaining = diff()
        if remaining:
            print("仍有问题（需 reset）:")
            for p in remaining:
                print("  -", p)
            return 1
        print("fixed")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
