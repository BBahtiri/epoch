"""What happens after a refusal: Epoch against a refusal log with a nightly query.

Every scenario starts with 200 orders of $200 of refundable credit and refunds of $70.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import asyncpg

from epoch_gate.contract import load_contracts
from epoch_gate.gate import Gate
from epoch_gate.report import build_report
from epoch_gate.watch import Watcher

from .arms import SHOP, reset
from .clock import time_passes

_AMOUNT = 7000
_ORDERS = [f"order-{number}" for number in range(200)]
_ONE = _ORDERS[0]


@dataclass(frozen=True)
class FollowUpResult:
    offered: int  # refusals handed back to an agent
    needless: int  # of these, the ones whose reason is not really gone
    missed: int  # refusals whose reason has gone, but that nobody got back
    refunds: int
    listed: int  # questions shown to a person because they were allowed and nothing was written


@dataclass(frozen=True)
class Offer:
    order: str
    ticket: object  # what the arm needs to pay this one


class FollowUpArm(Protocol):
    async def ask(self, order: str) -> None:
        """The agent asks whether the refund is possible, and then does nothing."""

    async def ask_and_pay(self, order: str) -> None:
        """The agent asks, and pays if the rules allow it."""

    async def wait(self, minutes: int) -> None: ...

    async def pick_up(self) -> list[Offer]: ...

    async def pay(self, offer: Offer) -> None: ...

    async def listed(self) -> int: ...


class EpochFollowUp:
    """Epoch with a watch that runs before and after every wait."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        contracts = load_contracts(SHOP / "contracts")
        self._pool = pool
        self._contract = contracts["refund_reserve"]
        self._gate = Gate(pool, contracts, "agent")
        self._watcher = Watcher(pool, contracts)

    async def ask(self, order: str) -> None:
        await self._gate.ask("refund_reserve", order, {"amount_minor": _AMOUNT})

    async def ask_and_pay(self, order: str) -> None:
        question = await self._gate.ask("refund_reserve", order, {"amount_minor": _AMOUNT})
        if question.allowed:
            await self._gate.commit("refund_reserve", question.question_id)

    async def wait(self, minutes: int) -> None:
        await self._watcher.check()
        await time_passes(self._pool, minutes)
        await self._watcher.check()

    async def pick_up(self) -> list[Offer]:
        offers = []
        while (found := await self._gate.reopened("refund_reserve")).found:
            offers.append(Offer(str(found.key), found.question_id))
        return offers

    async def pay(self, offer: Offer) -> None:
        await self._gate.commit("refund_reserve", str(offer.ticket))

    async def listed(self) -> int:
        async with self._pool.acquire() as conn:
            report = await build_report(conn, self._contract)
        return report.counts.get("unexplained", 0)


_LOG = """
create table if not exists bench.refusals (
  refusal_id   bigint generated always as identity primary key,
  order_id     text not null,
  amount_minor bigint not null,
  created_at   timestamptz not null default now(),
  done_at      timestamptz
);
truncate bench.refusals restart identity;
alter table shop.refunds add column if not exists created_at timestamptz not null default now();
"""
_ALLOWED_NOW = """
select l.refusal_id, l.order_id
from bench.refusals as l join shop.orders as o using (order_id)
where l.done_at is null and not o.hold and o.remaining_minor >= l.amount_minor
  and not exists (
    select from shop.refunds as r where r.order_id = l.order_id and r.created_at >= l.created_at
  )
order by l.refusal_id
"""


class NightlyQuery:
    """The refund code of a careful team: it logs every refusal, and a query looks every night
    for the ones that would pass now."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def ask(self, order: str) -> None:
        await self._pool.fetchrow(
            "select remaining_minor, hold from shop.orders where order_id = $1", order
        )

    async def ask_and_pay(self, order: str) -> None:
        async with self._pool.acquire() as conn, conn.transaction():
            if not await self._refund(conn, order):
                await conn.execute(
                    "insert into bench.refusals (order_id, amount_minor) values ($1, $2)",
                    order,
                    _AMOUNT,
                )

    async def wait(self, minutes: int) -> None:
        for table in ("bench.refusals", "shop.refunds"):
            await self._pool.execute(
                f"update {table} set created_at = created_at - make_interval(mins => $1)", minutes
            )

    async def pick_up(self) -> list[Offer]:
        rows = await self._pool.fetch(_ALLOWED_NOW)
        return [Offer(row["order_id"], row["refusal_id"]) for row in rows]

    async def pay(self, offer: Offer) -> None:
        async with self._pool.acquire() as conn, conn.transaction():
            mine = await conn.fetchval(
                "select true from bench.refusals where refusal_id = $1 and done_at is null "
                "for update",
                offer.ticket,
            )
            if mine and await self._refund(conn, offer.order):
                await conn.execute(
                    "update bench.refusals set done_at = now() where refusal_id = $1", offer.ticket
                )

    async def listed(self) -> int:
        return 0  # a question that was allowed leaves no trace

    async def _refund(self, conn: asyncpg.Connection, order: str) -> bool:
        row = await conn.fetchrow(
            "select remaining_minor, hold from shop.orders where order_id = $1 for no key update",
            order,
        )
        if row["hold"] or row["remaining_minor"] < _AMOUNT:
            return False
        await conn.execute(
            "update shop.orders set remaining_minor = remaining_minor - $2 where order_id = $1",
            order,
            _AMOUNT,
        )
        await conn.execute(
            "insert into shop.refunds (order_id, amount_minor) values ($1, $2)", order, _AMOUNT
        )
        return True


FOLLOW_UP_ARMS: dict[str, Callable[[asyncpg.Pool], FollowUpArm]] = {
    "nightly_query": NightlyQuery,
    "epoch": EpochFollowUp,
}


async def _hold(pool: asyncpg.Pool, on: bool, orders: list[str]) -> None:
    await pool.execute(
        "update shop.orders set hold = $1 where order_id = any($2::text[])", on, orders
    )


# Each scenario returns what an agent was handed at the end, and the orders it should have got.
_Handed = tuple[list[Offer], set[str]]


async def _cleared(pool: asyncpg.Pool, arm: FollowUpArm) -> _Handed:
    """All orders are on hold and refused. Then another system frees every fifth."""
    freed = _ORDERS[::5]
    await _hold(pool, True, _ORDERS)
    for order in _ORDERS:
        await arm.ask_and_pay(order)
    await _hold(pool, False, freed)
    await arm.wait(11)
    return await arm.pick_up(), set(freed)


async def _flapping(pool: asyncpg.Pool, arm: FollowUpArm) -> _Handed:
    """Refused, freed for five minutes, and on hold again."""
    await _hold(pool, True, [_ONE])
    await arm.ask_and_pay(_ONE)
    await _hold(pool, False, [_ONE])
    await arm.wait(5)
    await _hold(pool, True, [_ONE])
    await arm.wait(11)
    return await arm.pick_up(), set()


async def _paid_meanwhile(pool: asyncpg.Pool, arm: FollowUpArm) -> _Handed:
    """Refused and freed. Then the customer asks again and is paid."""
    await _hold(pool, True, [_ONE])
    await arm.ask_and_pay(_ONE)
    await _hold(pool, False, [_ONE])
    await arm.ask_and_pay(_ONE)
    await arm.wait(11)
    return await arm.pick_up(), set()


async def _crash(pool: asyncpg.Pool, arm: FollowUpArm) -> _Handed:
    """An agent picks the refusal up and stops. Half an hour later another one picks it up
    and pays. Then the first one wakes up and pays too."""
    await _hold(pool, True, [_ONE])
    await arm.ask_and_pay(_ONE)
    await _hold(pool, False, [_ONE])
    await arm.wait(11)
    first = await arm.pick_up()
    await arm.wait(31)
    second = await arm.pick_up()
    for offer in second + first:
        await arm.pay(offer)
    return second, {_ONE}


async def _silent(pool: asyncpg.Pool, arm: FollowUpArm) -> _Handed:
    """The rules allow the refund, but the agent never writes it."""
    await arm.ask(_ONE)
    await arm.wait(31)
    return await arm.pick_up(), set()


FOLLOW_UPS = {
    "cleared": _cleared,
    "flapping": _flapping,
    "paid_meanwhile": _paid_meanwhile,
    "crash": _crash,
    "silent": _silent,
}


async def run_follow_up(
    scenario: str, arm: Callable[[asyncpg.Pool], FollowUpArm], pool: asyncpg.Pool
) -> FollowUpResult:
    await reset(pool)
    await pool.execute(_LOG)
    await pool.executemany(
        "insert into shop.orders (order_id, total_minor, remaining_minor, currency, status) "
        "values ($1, 20000, 20000, 'USD', 'delivered')",
        [(order,) for order in _ORDERS],
    )
    running = arm(pool)
    offers, due = await FOLLOW_UPS[scenario](pool, running)
    handed = {offer.order for offer in offers}
    return FollowUpResult(
        offered=len(offers),
        needless=sum(offer.order not in due for offer in offers),
        missed=len(due - handed),
        refunds=await pool.fetchval("select count(*) from shop.refunds"),
        listed=await running.listed(),
    )
