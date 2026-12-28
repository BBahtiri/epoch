"""Shared helpers. conftest.py sets DSN to the throwaway test database."""

import asyncio
from contextlib import asynccontextmanager

import asyncpg

from epoch_gate.gate import Gate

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


async def refund(gate, amount, receipt=None, contract="refund_reserve"):
    """Read ord-7 unless a receipt is given, then commit."""
    if receipt is None:
        receipt = (await gate.read(contract, "ord-7")).receipt_id
    return await gate.commit(contract, receipt, {"amount_minor": amount})


async def race(pool, contracts, writers, amount, contract="refund_reserve"):
    """Each writer is its own principal: all read first, then all commit at once."""
    gates = [Gate(pool, contracts, f"agent-{i}") for i in range(writers)]
    receipts = [(await gate.read(contract, "ord-7")).receipt_id for gate in gates]
    calls = zip(gates, receipts, strict=True)
    return await asyncio.gather(*[refund(g, amount, r, contract) for g, r in calls])


def fail_at(point: str, error: Exception, times: int):
    """A fault that raises `error` the first `times` times that `point` is reached."""
    left = times

    async def fault(reached: str) -> None:
        nonlocal left
        if reached == point and left:
            left -= 1
            raise error

    return fault


@asynccontextmanager
async def locked_by_another_system(query: str = "select * from shop.orders for update"):
    conn = await asyncpg.connect(DSN)
    transaction = conn.transaction()
    await transaction.start()
    try:
        await conn.execute(query)
        yield
    finally:
        await transaction.rollback()
        await conn.close()


class _Other:
    def __init__(self, transaction) -> None:
        self._transaction = transaction
        self.committed = False

    async def commit(self) -> None:
        await self._transaction.commit()
        self.committed = True


@asynccontextmanager
async def uncommitted(query: str):
    """Another system's write that stays open until `commit` is called."""
    conn = await asyncpg.connect(DSN)
    transaction = conn.transaction()
    await transaction.start()
    other = _Other(transaction)
    try:
        await conn.execute(query)
        yield other
    finally:
        if not other.committed:
            await transaction.rollback()
        await conn.close()
