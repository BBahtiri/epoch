"""Test every refusal again, and reopen it once its reasons have been gone for a while.

The watch only reads the application's tables. It writes nothing but Epoch's own.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass

import asyncpg

from .cases import STATE
from .catalog import column_types
from .contract import Contract
from .db import Conn, connection, quote_name, quote_table
from .rules import cast_or_null, failing_sql, fixed_values

_log = logging.getLogger("epoch_gate")


@dataclass(frozen=True)
class Checked:
    """How many cases one check reopened and deleted."""

    reopened: int
    deleted: int


class Watcher:
    def __init__(
        self,
        pool: asyncpg.Pool,
        contracts: Mapping[str, Contract],
        *,
        every_s: float = 60.0,
        deadline_s: float = 90.0,
    ) -> None:
        self._pool = pool
        self._contracts = dict(contracts)
        self._every_s = every_s
        self._deadline_s = deadline_s
        self._checked_at: dict[str, float] = {}

    async def run(self) -> None:
        while True:
            for name, done in (await self.check()).items():
                if done.reopened or done.deleted:
                    line = f"{name}: {done.reopened} reopened, {done.deleted} deleted"
                    print(line, file=sys.stderr, flush=True)
            await asyncio.sleep(self._every_s)

    async def check(self) -> dict[str, Checked]:
        """Check every contract once. One that fails is missing from the result."""
        done = {}
        for name, contract in self._contracts.items():
            started = time.monotonic()
            last = self._checked_at.get(name)
            seen = last is not None and started - last <= 3 * self._every_s
            try:
                done[name] = await self._check(contract, continued=seen)
            except Exception as failure:  # only its type, because a message may hold data
                _log.warning("watch failed: %s: %s", name, type(failure).__name__)
            else:
                self._checked_at[name] = started
        return done

    async def _check(self, contract: Contract, *, continued: bool) -> Checked:
        async with connection(self._pool, self._deadline_s) as conn, conn.transaction():
            await conn.execute(
                "set local statement_timeout = 60000; set local lock_timeout = 2000; "
                "set local jit = off"  # compiling takes longer than the query itself
            )
            await conn.execute("select pg_advisory_xact_lock(hashtext('epoch_gate.watch'))")
            reopened = 0
            if not contract.caps:
                if not continued:
                    await self._start_over(conn, contract)
                await self._retest(conn, contract)
                reopened = await self._reopen(conn, contract)
            return Checked(reopened, await self._delete(conn, contract))

    async def _start_over(self, conn: Conn, contract: Contract) -> None:
        """Nobody saw what happened since the last check, so no wait counts any more."""
        await conn.execute(
            "update epoch.questions set passing_since = null where contract = $1 "
            "and successor is null and reopened_at is null and passing_since is not null",
            contract.name,
        )

    async def _retest(self, conn: Conn, contract: Contract) -> None:
        """Note since when the rules have passed. Rows without a change are not rewritten."""
        types = await column_types(conn, contract)
        key = quote_name(contract.target.key)
        stored_key = cast_or_null("q.target_key", types[contract.target.key])
        failing = failing_sql(contract, types, "q.args", "v.fixed", lenient=True)
        await conn.execute(
            "with tested as (select q.question_id, r.passes from epoch.questions as q "
            "cross join (select $2::jsonb as fixed) as v "
            f"left join {quote_table(contract.target.table)} as t on t.{key} = {stored_key} "
            f"cross join lateral (select t.{key} is not null and {failing} = '{{}}' as passes) "
            "as r where q.contract = $1 and q.successor is null and q.reopened_at is null "
            "and q.failing <> '{}' and r.passes <> (q.passing_since is not null) "
            "for no key update of q skip locked) update epoch.questions as q "
            "set passing_since = case when tested.passes then now() end "
            "from tested where q.question_id = tested.question_id",
            contract.name,
            fixed_values(contract),
        )

    async def _reopen(self, conn: Conn, contract: Contract) -> int:
        settled = await conn.fetch(
            "select q.question_id, q.args from epoch.questions as q "
            "where q.contract = $1 and q.successor is null and q.reopened_at is null "
            "and q.failing <> '{}' and q.passing_since <= now() - make_interval(mins => $2) "
            f"and {STATE} = 'blocked' for no key update of q skip locked",
            contract.name,
            contract.follow_up.settle_minutes,
        )
        due = [row["question_id"] for row in settled if contract.accepts(row["args"])]
        if due:
            await conn.execute(
                "update epoch.questions set reopened_at = now() "
                "where question_id = any($1::text[])",
                due,
            )
        return len(due)

    async def _delete(self, conn: Conn, contract: Contract) -> int:
        """Delete old cases without a write. The others protect against a second write."""
        old = await conn.fetch(
            "select q.case_id from epoch.questions as q "
            "where q.contract = $1 and q.successor is null "
            "and q.created_at < now() - make_interval(days => $2) "
            "and not exists (select 1 from epoch.operations as o "
            "where o.case_id = q.case_id and o.status = 'COMMITTED') "
            "for update of q skip locked",
            contract.name,
            contract.follow_up.keep_days,
        )
        if not old:
            return 0
        # A new statement, so it sees a write that finished before the questions were locked.
        rows = await conn.fetch(
            "select c.case_id from unnest($1::text[]) as c (case_id) "
            "where not exists (select 1 from epoch.operations as o "
            "where o.case_id = c.case_id and o.status = 'COMMITTED')",
            [row["case_id"] for row in old],
        )
        cases = [row["case_id"] for row in rows]
        for table in ("epoch.operations", "epoch.questions"):
            await conn.execute(
                f"delete from {table} where contract = $1 and case_id = any($2::text[])",
                contract.name,
                cases,
            )
        return len(cases)
