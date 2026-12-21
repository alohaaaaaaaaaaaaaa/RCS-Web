"""Execute the original, trusted PostgreSQL scripts in Alembic's transaction."""

from sqlalchemy.ext.asyncio import AsyncConnection

from alembic import op


async def _execute_asyncpg(connection: AsyncConnection, sql: str) -> None:
    # asyncpg.execute without bind arguments uses PostgreSQL's simple query
    # protocol. PostgreSQL handles quoted semicolons, comments and function bodies.
    driver = (await connection.get_raw_connection()).driver_connection
    if driver is None or not driver.is_in_transaction():
        raise RuntimeError("Alembic must start a PostgreSQL transaction before running scripts")
    await driver.execute(sql)


def execute_script(sql: str) -> None:
    """For fixed revision SQL only. Never interpolate data or user input."""
    context = op.get_context()
    if context.as_sql:
        context.impl.static_output(sql.strip())
    else:
        op.run_async(_execute_asyncpg, sql)
