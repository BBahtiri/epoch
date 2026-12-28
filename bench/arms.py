"""Five ways to write a refund. Each gives an agent a read and a write.

A read names the amount that the agent has in mind. Only Epoch uses it.
"""

from __future__ import annotations

import os
import secrets
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import asyncpg

from epoch_gate.contract import load_contracts
from epoch_gate.db import create_pool, install
from epoch_gate.gate import Gate

SHOP = Path(__file__).parent.parent / "examples" / "shop"
_DEFAULT_DSN = "postgresql://postgres:postgres@localhost:55432/postgres"

# Added to every arm's database, so that all of them work on the same tables. Only
# `exact_version` maintains the version column, and only `locked_sql` uses bench.requests.
_SETUP = """
alter table shop.orders add column if not exists version bigint not null default 0;
create schema if not exists bench;
create table if not exists bench.requests (
  agent        text not null,
  order_id     text not null,
  amount_minor bigint not null,
  refund_id    bigint not null,
  created_at   timestamptz not null default now()
);
create index if not exists requests_recent
  on bench.requests (agent, order_id, amount_minor, created_at);
"""
_SEED = """
insert into shop.orders (order_id, total_minor, remaining_minor, currency, status)
values ('ord-7', 10000, 10000, 'USD', 'delivered')
"""
_FACTS = "select remaining_minor, status, hold, version from shop.orders where order_id = $1"
_LOCK = (
    "select remaining_minor, hold, version from shop.orders where order_id = $1 for no key update"
)
_REFUND = (
    "insert into shop.refunds (order_id, amount_minor, operation_id) "
    "values ($1, $2, $3) returning refund_id"
)
_TAKE = "update shop.orders set remaining_minor = remaining_minor - $2 where order_id = $1"
_TAKE_IF_UNCHANGED = (
    f"{_TAKE} and remaining_minor >= $2 and not hold and status is not distinct from $3 "
    "returning order_id"
)
_TAKE_VERSIONED = (
    "update shop.orders set remaining_minor = remaining_minor - $2, version = version + 1 "
    "where order_id = $1"
)


@asynccontextmanager
async def own_database(max_size: int) -> AsyncIterator[asyncpg.Pool]:
    """A new shop database on the server in EPOCH_BENCH_DSN (by default the one from
    compose.yaml), dropped afterwards."""
    dsn = os.environ.get("EPOCH_BENCH_DSN", _DEFAULT_DSN)
    name = f"epoch_bench_{secrets.token_hex(4)}"
    server = await asyncpg.connect(dsn)
    try:
        await server.execute(f"create database {name}")
        try:
            pool = await create_pool(
                urlsplit(dsn)._replace(path=f"/{name}").geturl(), max_size=max_size
            )
            try:
                async with pool.acquire() as conn:
                    await conn.execute((SHOP / "schema.sql").read_text(encoding="utf-8"))
                    await install(conn)
                yield pool
            finally:
                await pool.close()
        finally:
            await server.execute(f"drop database {name} with (force)")
    finally:
        await server.close()


async def reset(pool: asyncpg.Pool) -> None:
    """Put the throwaway database back to one order with $100 of refundable credit."""
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(_SETUP)
        await conn.execute(
            "truncate shop.refunds, shop.orders, epoch.operations, epoch.questions, "
            "bench.requests restart identity"
        )
        await conn.execute(_SEED)


@dataclass(frozen=True)
class View:
    facts: Mapping[str, Any]  # what the agent is shown
    token: Any = None  # what the write needs from this read


@dataclass(frozen=True)
class Reply:
    status: str  # "done", "stale", "duplicate" or "refused"
    duplicate_of: str | None = None


class Unguarded:
    """Write whatever the agent asks for."""

    async def read(self, pool: asyncpg.Pool, agent: str, order: str, amount: int) -> View:
        row = await pool.fetchrow(_FACTS, order)
        return View(dict(row), row["version"])

    async def write(
        self,
        pool: asyncpg.Pool,
        agent: str,
        order: str,
        view: View,
        amount: int,
        confirm: str | None = None,
    ) -> Reply:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(_TAKE, order, amount)
            await conn.execute(_REFUND, order, amount, None)
        return Reply("done")


class LockedSql(Unguarded):
    """The strongest ordinary code: row lock, balance and hold checks, and a 10-minute
    duplicate check that answers a repeat with the first result."""

    async def write(self, pool, agent, order, view, amount, confirm=None) -> Reply:
        async with pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(_LOCK, order)
            first = await conn.fetchval(
                "select refund_id from bench.requests "
                "where agent = $1 and order_id = $2 and amount_minor = $3 "
                "and created_at > now() - interval '10 minutes' "
                "order by created_at desc limit 1",
                agent,
                order,
                amount,
            )
            if first is not None:
                return Reply("done")
            if row["hold"] or row["remaining_minor"] < amount:
                return Reply("refused")
            await conn.execute(_TAKE, order, amount)
            refund = await conn.fetchval(_REFUND, order, amount, None)
            await conn.execute(
                "insert into bench.requests (agent, order_id, amount_minor, refund_id) "
                "values ($1, $2, $3, $4)",
                agent,
                order,
                amount,
                refund,
            )
        return Reply("done")


class ConditionalUpdate(Unguarded):
    """One UPDATE that repeats the rules and the status that was read. Short, and strong
    against old facts, but it knows nothing about repeats."""

    async def write(self, pool, agent, order, view, amount, confirm=None) -> Reply:
        async with pool.acquire() as conn, conn.transaction():
            taken = await conn.fetchval(_TAKE_IF_UNCHANGED, order, amount, view.facts["status"])
            if taken is None:
                return Reply("refused")
            await conn.execute(_REFUND, order, amount, None)
        return Reply("done")


class ExactVersion(Unguarded):
    """Accept a write only if the row's version is the one that was read."""

    async def write(self, pool, agent, order, view, amount, confirm=None) -> Reply:
        async with pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(_LOCK, order)
            if row["version"] != view.token:
                return Reply("stale")
            if row["hold"] or row["remaining_minor"] < amount:
                return Reply("refused")
            await conn.execute(_TAKE_VERSIONED, order, amount)
            await conn.execute(_REFUND, order, amount, uuid.uuid4().hex)
        return Reply("done")


class Epoch:
    """Epoch Gate with the shop's refund_reserve contract, one principal per agent."""

    def __init__(self) -> None:
        self._contracts = load_contracts(SHOP / "contracts")
        self._gates: dict[tuple[asyncpg.Pool, str], Gate] = {}

    def _gate(self, pool: asyncpg.Pool, agent: str) -> Gate:
        if (pool, agent) not in self._gates:
            self._gates[pool, agent] = Gate(pool, self._contracts, agent)
        return self._gates[pool, agent]

    async def read(self, pool: asyncpg.Pool, agent: str, order: str, amount: int) -> View:
        question = await self._gate(pool, agent).ask(
            "refund_reserve", order, {"amount_minor": amount}
        )
        return View(question.facts, question.question_id)

    async def write(self, pool, agent, order, view, amount, confirm=None) -> Reply:
        outcome = await self._gate(pool, agent).commit("refund_reserve", view.token, confirm)
        if outcome.status == "COMMITTED":
            return Reply("done")
        if outcome.code == "STALE":
            return Reply("stale")
        if outcome.code == "POSSIBLE_DUPLICATE":
            return Reply("duplicate", outcome.duplicate_of)
        if outcome.code in ("LIMIT", "HOLD"):
            return Reply("refused")
        raise RuntimeError(f"unexpected outcome: {outcome.status} {outcome.code}")


Arm = Unguarded | Epoch
ARMS: dict[str, Arm] = {
    "unguarded": Unguarded(),
    "locked_sql": LockedSql(),
    "conditional_update": ConditionalUpdate(),
    "exact_version": ExactVersion(),
    "epoch": Epoch(),
}
