"""Time one read plus one write, with each client on an order of its own."""

from __future__ import annotations

import asyncio
import itertools
import math
import time
from dataclasses import dataclass

import asyncpg

from .arms import Arm, reset

_PLENTY = 10**12


@dataclass(frozen=True)
class Latency:
    p50_ms: float
    p95_ms: float
    p99_ms: float
    cycles_per_s: float


async def measure(
    arm: Arm, pool: asyncpg.Pool, clients: int, cycles: int, warmup: int = 200
) -> Latency:
    await reset(pool)
    await pool.executemany(
        "insert into shop.orders (order_id, total_minor, remaining_minor, currency, status) "
        "values ($1, $2, $2, 'USD', 'delivered')",
        [(f"bench-{i}", _PLENTY) for i in range(clients)],
    )
    # A new amount every time, so that no duplicate check ever answers a timed cycle.
    amounts = itertools.count(1)

    async def run(total: int) -> list[float]:
        left = total
        times: list[float] = []

        async def client(number: int) -> None:
            nonlocal left
            agent, order = f"client-{number}", f"bench-{number}"
            while left:
                left -= 1
                amount = next(amounts)
                started = time.perf_counter()
                view = await arm.read(pool, agent, order, amount)
                reply = await arm.write(pool, agent, order, view, amount)
                times.append((time.perf_counter() - started) * 1000)
                if reply.status != "done":
                    raise RuntimeError(f"a timed write was not done: {reply.status}")

        await asyncio.gather(*[client(i) for i in range(clients)])
        return times

    await run(warmup)
    started = time.perf_counter()
    times = sorted(await run(cycles))
    elapsed = time.perf_counter() - started

    def percentile(share: float) -> float:
        return times[math.ceil(share * len(times)) - 1]

    return Latency(percentile(0.50), percentile(0.95), percentile(0.99), cycles / elapsed)
