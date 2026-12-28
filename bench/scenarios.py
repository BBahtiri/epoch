"""Scripted agents with one fixed policy, run against each arm."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import asyncpg

from .arms import Arm, Reply, View, reset

ORDER = "ord-7"
AGENTS = 20


@dataclass(frozen=True)
class ScenarioResult:
    paid_minor: int
    refunds: int
    attempts: int  # write calls sent
    accepted: int  # refunds an agent was told are done
    silently_dropped: int  # told done, but no refund exists


class _Run:
    def __init__(self, arm: Arm, pool: asyncpg.Pool) -> None:
        self.arm = arm
        self.pool = pool
        self.attempts = 0
        self.accepted = 0

    async def read(self, agent: str, amount: int) -> View:
        return await self.arm.read(self.pool, agent, ORDER, amount)

    async def write(self, agent: str, view: View, amount: int, confirm: str | None = None) -> Reply:
        self.attempts += 1
        return await self.arm.write(self.pool, agent, ORDER, view, amount, confirm)


def _wants(view: View, amount: int) -> bool:
    """An agent only asks for a refund that the facts it was shown allow."""
    facts = view.facts
    return (
        facts["status"] == "delivered" and not facts["hold"] and facts["remaining_minor"] >= amount
    )


async def _crowd(run: _Run, amount: int, *, after_first_read: str | None = None) -> None:
    """Rounds: every unfinished agent reads, then all of them write at once."""
    waiting = [f"agent-{i}" for i in range(AGENTS)]
    for round_number in range(AGENTS + 1):
        views = await asyncio.gather(*[run.read(agent, amount) for agent in waiting])
        willing = [(a, v) for a, v in zip(waiting, views, strict=True) if _wants(v, amount)]
        if round_number == 0 and after_first_read:
            await run.pool.execute(after_first_read)
        replies = await asyncio.gather(*[run.write(a, v, amount) for a, v in willing])
        run.accepted += sum(reply.status == "done" for reply in replies)
        waiting = [a for (a, _), r in zip(willing, replies, strict=True) if r.status == "stale"]
        if not waiting:
            return
    raise RuntimeError("agents never finished")


async def _finish(
    run: _Run, agent: str, view: View, amount: int, *, confirm_duplicate: bool = False
) -> None:
    """Write until it is settled: read again on stale, and on a possible duplicate either
    confirm that it is a second refund or accept that the first one did it."""
    reply = await run.write(agent, view, amount)
    for _ in range(3):
        if reply.status == "stale":
            view = await run.read(agent, amount)
            if not _wants(view, amount):
                return
            reply = await run.write(agent, view, amount)
        elif reply.status == "duplicate" and confirm_duplicate:
            reply = await run.write(agent, view, amount, reply.duplicate_of)
        else:
            run.accepted += reply.status in ("done", "duplicate")
            return
    raise RuntimeError("the write never settled")


async def _over_limit(run: _Run) -> None:
    await _crowd(run, 7000)


async def _all_valid(run: _Run) -> None:
    await _crowd(run, 100)


async def _outdated(run: _Run) -> None:
    # Another system, one that knows nothing about version columns.
    change = f"update shop.orders set status = 'disputed' where order_id = '{ORDER}'"
    await _crowd(run, 100, after_first_read=change)


async def _lost_reply_same_call(run: _Run) -> None:
    view = await run.read("agent-0", 100)
    await run.write("agent-0", view, 100)  # the reply never arrives
    await _finish(run, "agent-0", view, 100)


async def _lost_reply_new_read(run: _Run) -> None:
    await run.write("agent-0", await run.read("agent-0", 100), 100)  # the reply never arrives
    await _finish(run, "agent-0", await run.read("agent-0", 100), 100)


async def _genuine_repeat(run: _Run) -> None:
    for _ in range(2):
        await _finish(run, "agent-0", await run.read("agent-0", 100), 100, confirm_duplicate=True)


SCENARIOS = {
    "over_limit": _over_limit,
    "all_valid": _all_valid,
    "outdated": _outdated,
    "lost_reply_same_call": _lost_reply_same_call,
    "lost_reply_new_read": _lost_reply_new_read,
    "genuine_repeat": _genuine_repeat,
}


async def run_scenario(name: str, arm: Arm, pool: asyncpg.Pool) -> ScenarioResult:
    await reset(pool)
    run = _Run(arm, pool)
    await SCENARIOS[name](run)
    row = await pool.fetchrow(
        "select coalesce(sum(amount_minor), 0)::bigint as paid, count(*) as refunds "
        "from shop.refunds"
    )
    return ScenarioResult(
        paid_minor=row["paid"],
        refunds=row["refunds"],
        attempts=run.attempts,
        accepted=run.accepted,
        silently_dropped=max(0, run.accepted - row["refunds"]),
    )
