"""`python -m bench`: run every scenario and time every arm, then write the results.

The benchmark creates a database of its own on the server in EPOCH_BENCH_DSN (by default
the one from compose.yaml) and drops it afterwards.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import platform
import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg

from epoch_gate.db import create_pool, install

from .arms import ARMS, SHOP
from .latency import Latency, measure
from .scenarios import SCENARIOS, ScenarioResult, run_scenario
from .verdict import LIMIT_MS, verdict

_DEFAULT_DSN = "postgresql://postgres:postgres@localhost:55432/postgres"
_SETTINGS = ("fsync", "synchronous_commit", "full_page_writes", "shared_buffers", "max_connections")

_LIMIT_HISTORY = (
    "The limit was changed after the measurement. It was under 10 ms until 2026-12-28, when a run "
    "that measured 12.5 ms failed it. The maintainer accepted that delay, so the limit is now "
    "12.5 ms."
)


def _dollars(minor: int) -> str:
    return f"${minor / 100:,.0f}" if minor % 100 == 0 else f"${minor / 100:,.2f}"


def _times(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


_SUMMARY = {
    "over_limit": lambda r: f"paid {_dollars(r.paid_minor)}",
    "all_valid": lambda r: f"{r.accepted} done in {_times(r.attempts, 'attempt')}",
    "outdated": lambda r: f"{r.accepted} accepted",
    "lost_reply_same_call": lambda r: _times(r.refunds, "refund"),
    "lost_reply_new_read": lambda r: _times(r.refunds, "refund"),
    "genuine_repeat": lambda r: (
        f"{_times(r.refunds, 'refund')}, {r.silently_dropped} silently dropped"
    ),
}


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    lines = [header, ["---"] * len(header), *rows]
    return ["| " + " | ".join(line) + " |" for line in lines]


async def _environment(pool: asyncpg.Pool) -> list[str]:
    version = await pool.fetchval("show server_version")
    settings = [f"{name}={await pool.fetchval(f'show {name}')}" for name in _SETTINGS]
    return [
        f"- PostgreSQL {version}, {', '.join(settings)}",
        f"- Python {platform.python_version()}, {platform.system()} {platform.release()}, "
        f"{os.cpu_count()} CPUs",
        "- Database and clients on the same machine, so there is no network time in these numbers",
        "- All clients share one Python process, and a p99 can move by several ms between runs",
    ]


def _report(
    command: str,
    environment: list[str],
    scenarios: dict[tuple[str, str], ScenarioResult],
    runs: list[dict[tuple[str, int], Latency]],
    judged: dict[tuple[str, int], Latency],
    reasons: list[str],
) -> str:
    counts = sorted({clients for _, clients in judged})
    lines = [
        "# Benchmark results",
        "",
        f"Run on {datetime.now(UTC):%Y-%m-%d %H:%M} UTC with `{command}`.",
        "",
        "## Verdict",
        "",
    ]
    if reasons:
        lines += ["**Stop and rethink.**", "", *[f"- Epoch {reason}" for reason in reasons]]
    else:
        lines += [
            "**Continue.** Epoch meets every row, beats locked SQL on `outdated` and "
            f"`genuine_repeat`, and adds at most {LIMIT_MS} ms at p99.",
        ]
    lines += ["", _LIMIT_HISTORY]
    lines += ["", "## Where it ran", "", *environment, "", "## Scenarios", ""]
    lines += _table(
        ["Scenario", *ARMS],
        [[name, *[_SUMMARY[name](scenarios[arm, name]) for arm in ARMS]] for name in SCENARIOS],
    )
    lines += ["", "Every number for every scenario:", ""]
    lines += _table(
        ["Scenario", "Arm", "Paid (minor)", "Refunds", "Writes sent", "Told done", "Dropped"],
        [
            [name, arm, str(r.paid_minor), str(r.refunds), str(r.attempts), str(r.accepted)]
            + [str(r.silently_dropped)]
            for name in SCENARIOS
            for arm in ARMS
            for r in [scenarios[arm, name]]
        ],
    )
    lines += [
        "",
        "## Latency",
        "",
        "One cycle is one read and one write. Each client has an order of its own.",
        "",
    ]
    lines += _table(
        ["Run", "Clients", "Arm", "p50 ms", "p95 ms", "p99 ms", "Cycles/s"],
        [
            [str(number), str(clients), arm, f"{t.p50_ms:.1f}", f"{t.p95_ms:.1f}"]
            + [f"{t.p99_ms:.1f}", f"{t.cycles_per_s:.0f}"]
            for number, run in enumerate(runs, 1)
            for clients in counts
            for arm in ARMS
            for t in [run[arm, clients]]
        ],
    )
    lines += [
        "",
        "Added by Epoch at p99, compared with locked SQL. The verdict uses the worst run.",
        "",
    ]
    lines += _table(
        ["Clients", *[f"Run {n}" for n in range(1, len(runs) + 1)]],
        [
            [str(clients)] + [f"{_added(run, clients):+.1f} ms" for run in runs]
            for clients in counts
        ],
    )
    return "\n".join(lines) + "\n"


def _added(run: dict[tuple[str, int], Latency], clients: int) -> float:
    return run["epoch", clients].p99_ms - run["locked_sql", clients].p99_ms


async def _bench(args: argparse.Namespace, dsn: str) -> list[str]:
    name = f"epoch_bench_{secrets.token_hex(4)}"
    server = await asyncpg.connect(dsn)
    try:
        await server.execute(f"create database {name}")
        try:
            pool = await create_pool(
                urlsplit(dsn)._replace(path=f"/{name}").geturl(), max_size=max(args.clients) + 5
            )
            try:
                return await _measure_all(args, pool)
            finally:
                await pool.close()
        finally:
            await server.execute(f"drop database {name} with (force)")
    finally:
        await server.close()


async def _measure_all(args: argparse.Namespace, pool: asyncpg.Pool) -> list[str]:
    async with pool.acquire() as conn:
        await conn.execute((SHOP / "schema.sql").read_text(encoding="utf-8"))
        await install(conn)
    scenarios = {}
    for arm_name, arm in ARMS.items():
        for scenario in SCENARIOS:
            scenarios[arm_name, scenario] = await run_scenario(scenario, arm, pool)
    print("scenarios done", file=sys.stderr)
    runs: list[dict[tuple[str, int], Latency]] = []
    for number in range(1, args.repeat + 1):
        run = {}
        for clients in args.clients:
            for arm_name, arm in ARMS.items():
                run[arm_name, clients] = await measure(arm, pool, clients, args.cycles)
                print(f"run {number}: {arm_name}, {clients} clients done", file=sys.stderr)
        runs.append(run)
    judged = {}
    for clients in args.clients:
        worst = max(runs, key=lambda run: _added(run, clients))
        for arm_name in ARMS:
            judged[arm_name, clients] = worst[arm_name, clients]
    reasons = verdict(scenarios, judged)
    command = (
        f"python -m bench --clients {' '.join(map(str, args.clients))} "
        f"--cycles {args.cycles} --repeat {args.repeat}"
    )
    report = _report(command, await _environment(pool), scenarios, runs, judged, reasons)
    args.out.write_text(report, encoding="utf-8")
    return reasons


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m bench", description=__doc__)
    parser.add_argument("--clients", type=int, nargs="+", default=[1, 5, 20])
    parser.add_argument("--cycles", type=int, default=2000)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "results.md")
    args = parser.parse_args()
    reasons = asyncio.run(_bench(args, os.environ.get("EPOCH_BENCH_DSN", _DEFAULT_DSN)))
    print("\n".join(reasons) or "continue", file=sys.stderr)
    print(f"written: {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
