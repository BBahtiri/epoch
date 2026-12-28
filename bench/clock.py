"""Simulated time."""

from __future__ import annotations

import asyncpg

_TIMES = {
    "epoch.questions": ("created_at", "answer_by", "passing_since", "reopened_at"),
    "epoch.operations": ("created_at",),
}


async def time_passes(pool: asyncpg.Pool, minutes: int) -> None:
    """Let time pass without waiting: every time that Epoch has stored moves into the past."""
    async with pool.acquire() as conn, conn.transaction():
        for table, columns in _TIMES.items():
            changes = ", ".join(f"{c} = {c} - make_interval(mins => $1)" for c in columns)
            await conn.execute(f"update {table} set {changes}", minutes)
