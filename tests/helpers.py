"""Shared helpers. conftest.py sets DSN to the throwaway test database."""

import asyncpg

DSN = ""


async def sql(query: str) -> None:
    """Run a statement on a separate connection, as another system would."""
    conn = await asyncpg.connect(DSN)
    try:
        await conn.execute(query)
    finally:
        await conn.close()


async def balance(pool: asyncpg.Pool) -> int:
    return await pool.fetchval("select remaining_minor from shop.orders where order_id = 'ord-7'")


async def refunds(pool: asyncpg.Pool) -> list[int]:
    rows = await pool.fetch("select amount_minor from shop.refunds order by refund_id")
    return [row["amount_minor"] for row in rows]
