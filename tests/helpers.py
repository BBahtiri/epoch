"""Shared helpers. conftest.py sets DSN to the throwaway test database."""

import asyncio
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import asyncpg

from bench.clock import time_passes as time_passes
from epoch_gate.cases import STATE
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


async def states(pool):
    """The state of every case, oldest first."""
    rows = await pool.fetch(
        f"select {STATE} as state from epoch.questions as q "
        "where q.successor is null order by q.created_at"
    )
    return [row["state"] for row in rows]


async def ask(gate, amount=7000, contract="refund_reserve", key="ord-7"):
    return await gate.ask(contract, key, {"amount_minor": amount})


async def refund(gate, amount, question=None, contract="refund_reserve"):
    """Ask about ord-7 unless a question is given, then commit."""
    if question is None:
        question = (await ask(gate, amount, contract)).question_id
    return await gate.commit(contract, question)


async def race(pool, contracts, writers, amount, contract="refund_reserve"):
    """Each writer is its own principal: all ask first, then all commit at once."""
    gates = [Gate(pool, contracts, f"agent-{i}") for i in range(writers)]
    questions = [(await ask(gate, amount, contract)).question_id for gate in gates]
    calls = zip(gates, questions, strict=True)
    return await asyncio.gather(*[gate.commit(contract, q) for gate, q in calls])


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


class SilentNetwork:
    """A relay to the database that can stop passing anything on, as a dead network does."""

    def __init__(self) -> None:
        self.silent = False
        self._writers: list[asyncio.StreamWriter] = []

    async def __aenter__(self) -> "SilentNetwork":
        target = urlsplit(DSN)
        self._to = (target.hostname, target.port)
        self._server = await asyncio.start_server(self._relay, "127.0.0.1", 0)
        login = target.netloc.rpartition("@")[0]
        port = self._server.sockets[0].getsockname()[1]
        self.dsn = target._replace(netloc=f"{login}@127.0.0.1:{port}").geturl()
        return self

    async def __aexit__(self, *_: object) -> None:
        self._server.close()
        for writer in self._writers:
            writer.transport.abort()  # so the database rolls back what was left open

    async def _relay(self, reader, writer) -> None:
        up_reader, up_writer = await asyncio.open_connection(*self._to)
        self._writers += [writer, up_writer]
        await asyncio.gather(
            self._pass_on(reader, up_writer),
            self._pass_on(up_reader, writer),
            return_exceptions=True,
        )

    async def _pass_on(self, source, sink) -> None:
        while data := await source.read(65536):
            if not self.silent:
                sink.write(data)
        sink.close()


async def answered(call, within: float = 8):
    """The finished task of `call`. A plain timeout would hang too: it waits for the cancel."""
    task = asyncio.ensure_future(call)
    done, _ = await asyncio.wait([task], timeout=within)
    assert done, f"no answer after {within} s"
    return task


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
