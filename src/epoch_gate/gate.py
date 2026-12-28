"""Answer and store questions, and write only while the answer still holds."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import random
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from functools import partial
from typing import Any

import asyncpg
from asyncpg.exceptions._base import DataError as ArgumentEncodingError
from asyncpg.exceptions._base import InternalClientError
from pydantic import JsonValue

from .cases import STATE
from .catalog import column_types, key_type
from .contract import Contract, InvalidArgs, is_storable_text
from .db import Conn, NoConnection, connection, quote_name, quote_table
from .outcome import (
    CLOSE_REASONS,
    REOPENED,
    Outcome,
    Question,
    Reopened,
    agent_facts,
    agent_value,
    answer,
    error,
    outcome,
)
from .rules import failing_sql, fixed_values

Fault = Callable[[str], Awaitable[None]]

_NOT_FOUND = Question(found=False)
# No contract can name a column like this, so the alias never hides one.
_ROW = '"epoch row"'
# A key or an argument that its column cannot hold.
_MISFITS = (ArgumentEncodingError, asyncpg.DataError, asyncpg.CheckViolationError)
# The database said no, and the transaction was rolled back.
_REFUSALS = (
    asyncpg.IntegrityConstraintViolationError,
    asyncpg.DataError,
    asyncpg.RaiseError,
    asyncpg.InsufficientPrivilegeError,
    ArgumentEncodingError,
)
# Nothing was written and the same call can simply run again.
_COLLISIONS = (asyncpg.DeadlockDetectedError, asyncpg.SerializationError)
_TIMEOUTS = (asyncpg.LockNotAvailableError, asyncpg.QueryCanceledError)
# The connection broke, so the commit may or may not have happened.
_LOST = (
    OSError,
    asyncpg.PostgresConnectionError,
    asyncpg.AdminShutdownError,
    asyncpg.CrashShutdownError,
    asyncpg.CannotConnectNowError,
    asyncpg.InterfaceError,
    InternalClientError,  # what asyncpg raises when the server drops the session mid-transaction
)
_ATTEMPTS = 3

_log = logging.getLogger("epoch_gate")


def operation_id(principal: str, contract: str, question_id: str, distinct_from: str | None) -> str:
    """The same call is the same operation, however often it is sent."""
    parts = [principal, contract, question_id, distinct_from]
    canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _is_text(value: object) -> bool:
    return type(value) is str and is_storable_text(value)


def _same(seen: object, now: object) -> bool:
    """JSON equality: unlike Python's ==, true is not 1."""
    if isinstance(seen, bool) or isinstance(now, bool):
        return seen is now
    if isinstance(seen, dict) and isinstance(now, dict):
        return seen.keys() == now.keys() and all(_same(seen[k], now[k]) for k in seen)
    if isinstance(seen, list) and isinstance(now, list):
        return len(seen) == len(now) and all(map(_same, seen, now))
    return seen == now


def _columns(names: Iterable[str]) -> str:
    return ", ".join(f"t.{quote_name(name)}" for name in dict.fromkeys(names))


class Gate:
    def __init__(
        self,
        pool: asyncpg.Pool,
        contracts: Mapping[str, Contract],
        principal: str,
        *,
        lock_timeout_ms: int = 2000,
        deadline_s: float = 10.0,
        fault: Fault | None = None,
    ) -> None:
        self._pool = pool
        self._contracts = dict(contracts)
        self._principal = principal
        self._lock_timeout_ms = lock_timeout_ms
        self._deadline_s = deadline_s
        self._fault = fault
        self._key_types: dict[str, str] = {}
        self._column_types: dict[str, dict[str, str]] = {}

    @property
    def contracts(self) -> Mapping[str, Contract]:
        return self._contracts

    async def ask(self, contract: str, key: str | int, args: Mapping[str, object]) -> Question:
        """Whether the rules allow this now. Raises InvalidArgs if the arguments do not fit."""
        found = self._contracts[contract]
        checked = found.validate_args(args)
        async with connection(self._pool, self._deadline_s) as conn:
            if not await self._key_fits(conn, found, key):
                return _NOT_FOUND
            try:
                # A limit short of the deadline, so that the database stops waiting too.
                stored = await self._store(conn, found, key, checked, limit_s=self._deadline_s / 2)
            except _MISFITS as misfit:
                if not await self._exists(conn, found, key):
                    return _NOT_FOUND
                raise InvalidArgs("an argument does not fit its column") from misfit
        if stored is None:
            return _NOT_FOUND
        return answer(
            stored["question_id"],
            stored["failing"],
            agent_facts(stored["seen"]),
            watched=not found.caps,
        )

    async def commit(
        self, contract: str, question_id: str, distinct_from: str | None = None
    ) -> Outcome:
        found = self._contracts[contract]
        if not _is_text(question_id):
            return error("UNKNOWN_QUESTION")
        if distinct_from is not None and not _is_text(distinct_from):
            return error("INVALID_ARGS")
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                result = await self._attempt(found, question_id, distinct_from)
                await self._at("after_commit")
                return result
            except NoConnection:
                return error("BUSY")
            except _COLLISIONS:
                if attempt < _ATTEMPTS:
                    await asyncio.sleep(random.uniform(0.01, 0.05))
            except _TIMEOUTS:
                return error("BUSY")
            except _REFUSALS:
                return error("DB_REFUSED")
            except _LOST:
                return error("OUTCOME_UNKNOWN")
            except asyncpg.PostgresError as refused:
                # Any other error reply aborts the transaction. No message: it may hold data.
                _log.warning("database refused: %s %s", type(refused).__name__, refused.sqlstate)
                return error("DB_REFUSED")
        return error("BUSY")

    async def close(self, contract: str, question_id: str, reason: str) -> Outcome:
        """Note why nothing will be written, on the newest question of the case."""
        if reason not in CLOSE_REASONS:
            return error("INVALID_ARGS")
        if not _is_text(question_id):
            return error("UNKNOWN_QUESTION")
        try:
            async with self._transaction() as conn:
                return await self._close(conn, contract, question_id, reason)
        except (NoConnection, *_TIMEOUTS):
            return error("BUSY")

    async def reopened(self, contract: str) -> Reopened:
        """Lend the agent its oldest reopened question, tested again and with current facts."""
        found = self._contracts[contract]
        while True:  # every round takes one question off the list
            async with self._transaction() as conn:
                old = await conn.fetchrow(
                    "select q.question_id, q.case_id, q.target_key, q.args, q.offers, "
                    "(select f.created_at from epoch.questions as f "
                    "where f.question_id = q.case_id) as first_asked_at "
                    "from epoch.questions as q where q.contract = $1 and q.principal = $2 "
                    # On the locked row itself, so that it is tested again if another session
                    # has just taken the question. Otherwise both would get it.
                    "and q.successor is null and (q.reopened_at is not null or q.offers > 0) "
                    f"and {STATE} = 'reopened' "
                    "order by q.created_at limit 1 for no key update of q skip locked",
                    contract,
                    self._principal,
                )
                if old is None:
                    return Reopened(found=False)
                await self._at("picked")
                key = await self._key(conn, found, old["target_key"])
                if not found.accepts(old["args"]):
                    await self._refuse(conn, old, ["QUESTION_OUTDATED"])
                    continue
                new = await self._store(conn, found, key, old["args"], replaces=old, offered=True)
                if new is None:
                    await self._refuse(conn, old, ["NOT_FOUND"])
                    continue
            if not new["failing"]:  # otherwise the watch follows the new question
                return Reopened(
                    found=True,
                    question_id=new["question_id"],
                    key=key,
                    args=old["args"],
                    facts=agent_facts(new["seen"]),
                    first_asked_at=old["first_asked_at"].isoformat(timespec="seconds"),
                    message=REOPENED,
                )

    @contextlib.asynccontextmanager
    async def _transaction(self) -> AsyncIterator[Conn]:
        """A transaction that the database gives up on before its connection is dropped."""
        async with (
            connection(self._pool, self._deadline_s) as conn,
            conn.transaction(isolation="read_committed"),
        ):
            await conn.execute(
                f"set local lock_timeout = {int(self._lock_timeout_ms)}; "
                "set local statement_timeout = 5000"
            )
            yield conn

    async def _at(self, point: str) -> None:
        """Where tests make things go wrong."""
        if self._fault is not None:
            await self._fault(point)

    async def _close(self, conn: Conn, contract: str, question_id: str, reason: str) -> Outcome:
        case = await conn.fetchval(
            "select case_id from epoch.questions "
            "where question_id = $1 and principal = $2 and contract = $3",
            question_id,
            self._principal,
            contract,
        )
        if case is None:
            return error("UNKNOWN_QUESTION")
        newest = await conn.fetchval(
            "select question_id from epoch.questions "
            "where case_id = $1 and successor is null for no key update",
            case,
        )
        if newest is None:  # a write that just finished replaced it while this waited
            return error("BUSY")
        # A new statement, so it sees a write that this one waited for.
        if await conn.fetchval(
            "select exists (select 1 from epoch.operations "
            "where case_id = $1 and status = 'COMMITTED')",
            case,
        ):
            return error("QUESTION_USED")
        await conn.execute(
            "update epoch.questions set closed = $2 where question_id = $1", newest, reason
        )
        return outcome("CLOSED", "NOTED")

    async def _attempt(
        self, contract: Contract, question_id: str, distinct_from: str | None
    ) -> Outcome:
        """One transaction: check, write and record the outcome, or none of them."""
        operation = operation_id(self._principal, contract.name, question_id, distinct_from)
        async with self._transaction() as conn:
            question = await conn.fetchrow(
                "select question_id, case_id, successor, contract_digest, target_key, args, seen, "
                "offers, closed from epoch.questions "
                "where question_id = $1 and principal = $2 and contract = $3 for no key update",
                question_id,
                self._principal,
                contract.name,
            )
            if question is None:
                return error("UNKNOWN_QUESTION")
            claimed = await conn.fetchval(
                "insert into epoch.operations (operation_id, question_id, case_id, principal, "
                "contract, target_key, args, status, code, result) "
                "values ($1, $2, $3, $4, $5, $6, $7, 'PENDING', '', '{}') "
                "on conflict (operation_id) do nothing returning operation_id",
                operation,
                question_id,
                question["case_id"],
                self._principal,
                contract.name,
                question["target_key"],
                question["args"],
            )
            if claimed is None:  # this exact call already ran: hand back what it got
                first = await conn.fetchval(
                    "select result from epoch.operations where operation_id = $1", operation
                )
                return Outcome(**first, replayed=True)
            result = await self._decide(conn, contract, question, operation, distinct_from)
            await conn.execute(
                # The time it was done. It may have waited long for the row, and whoever asked
                # meanwhile did not see this write.
                "update epoch.operations set status = $2, code = $3, result = $4, "
                "created_at = clock_timestamp() where operation_id = $1",
                operation,
                result.status,
                result.code,
                result.stored(),
            )
            await self._at("before_commit")
        return result

    async def _decide(
        self,
        conn: Conn,
        contract: Contract,
        question: asyncpg.Record,
        operation: str,
        distinct_from: str | None,
    ) -> Outcome:
        key = await self._key(conn, contract, question["target_key"])
        # A cap counts child rows, so inserting one elsewhere has to wait. Only FOR UPDATE
        # conflicts with the key-share lock that the child's foreign key takes.
        lock = "for update" if contract.caps else "for no key update"
        row = await self._row(conn, contract, key, contract.show, lock=lock)
        if row is None:
            await self._refuse(conn, question, ["NOT_FOUND"])
            return outcome("REJECTED", "NOT_FOUND", operation_id=operation, failing=["NOT_FOUND"])
        reply = partial(outcome, operation_id=operation, current=agent_facts(row))
        # The question is locked, so any other write of its case has committed by now.
        checks = await self._checks(conn, contract, key, question)
        if checks["used"]:
            return reply("CONFLICT", "QUESTION_USED")
        if question["successor"] is not None:
            return reply("CONFLICT", "QUESTION_REPLACED")
        if question["closed"] is not None:
            return reply("CONFLICT", "QUESTION_CLOSED")
        if question["contract_digest"] != contract.digest():
            if not contract.accepts(question["args"]):
                # A successor could then write what the new contract forbids.
                return reply("CONFLICT", "QUESTION_OUTDATED")
            new = await self._renew(conn, contract, key, question)
            return reply("CONFLICT", "CONTRACT_CHANGED", **new)
        seen = question["seen"]
        if any(not _same(seen[column], row[column]) for column in contract.guard):
            changed: dict[str, JsonValue] = {
                column: {"seen": agent_value(seen[column]), "now": agent_value(row[column])}
                for column in contract.show
                if not _same(seen[column], row[column])
            }
            new = await self._renew(conn, contract, key, question)
            return reply("CONFLICT", "STALE", changed=changed, **new)
        earlier = checks["earlier"]
        if earlier is not None and earlier != distinct_from:
            return reply(
                "CONFLICT",
                "POSSIBLE_DUPLICATE",
                question_id=question["question_id"],
                duplicate_of=earlier,
            )
        failing = checks["failing"]
        if failing:
            await self._refuse(conn, question, failing)
            return reply("REJECTED", failing[0], failing=failing)
        await self._write(conn, contract, key, operation, question["args"])
        after = await self._row(conn, contract, key, contract.show)
        return outcome("COMMITTED", "OK", operation_id=operation, current=agent_facts(after or {}))

    async def _checks(
        self, conn: Conn, contract: Contract, key: str | int, question: asyncpg.Record
    ) -> asyncpg.Record:
        """Whether the case has a write, the latest write that this one may repeat, and every
        rule and cap that fails. A write repeats an identical one by the same principal inside
        the contract's window. A reopened question is old, so there any later write for the
        record counts."""
        # A new statement, so under READ COMMITTED it sees everything committed
        # before the row lock was granted.
        types = await self._types(conn, contract)
        failing = failing_sql(contract, types, "v.args", "v.fixed", lenient=True)
        target = contract.target
        checks = await conn.fetchrow(
            "select exists (select 1 from epoch.operations as o "
            "where o.case_id = $4 and o.status = 'COMMITTED') as used, "
            "(select o.operation_id from epoch.operations as o "
            "where o.contract = $5 and o.target_key = $6 and o.status = 'COMMITTED' "
            "and (o.principal = $7 and o.args = v.args "
            "and $8 > 0 and o.created_at > now() - make_interval(mins => $8) "
            "or $9 and o.created_at >= "
            "(select f.created_at from epoch.questions as f where f.question_id = $4)) "
            f"order by o.created_at desc limit 1) as earlier, {failing} as failing "
            f"from {quote_table(target.table)} as t "
            "cross join (select $2::jsonb as args, $3::jsonb as fixed) as v "
            f"where t.{quote_name(target.key)} = $1",
            key,
            question["args"],
            fixed_values(contract),
            question["case_id"],
            contract.name,
            question["target_key"],
            self._principal,
            contract.duplicate_window_minutes,
            question["offers"] > 0,
        )
        if checks is None:
            raise LookupError("a locked row has gone")
        return checks

    async def _refuse(self, conn: Conn, question: asyncpg.Record, failing: list[str]) -> None:
        """Keep the reasons, and let the watch start again from here."""
        await conn.execute(
            "update epoch.questions set failing = $2, passing_since = null, reopened_at = null "
            "where question_id = $1",
            question["question_id"],
            failing,
        )

    async def _renew(
        self, conn: Conn, contract: Contract, key: str | int, question: asyncpg.Record
    ) -> dict[str, Any]:
        """Replace the question, so that the agent can decide again at once."""
        new = await self._store(conn, contract, key, question["args"], replaces=question)
        if new is None:
            raise LookupError("a locked row has gone")
        return {"question_id": new["question_id"], "failing": new["failing"]}

    async def _row(
        self,
        conn: Conn,
        contract: Contract,
        key: str | int,
        columns: Iterable[str],
        *,
        lock: str = "",
    ) -> dict[str, Any] | None:
        target = contract.target
        statement = (
            f"select to_jsonb({_ROW}) from (select {_columns(columns)} "
            f"from {quote_table(target.table)} as t where t.{quote_name(target.key)} = $1 "
            f"{lock}) as {_ROW}"
        )
        row: dict[str, Any] | None = await conn.fetchval(statement, key)
        return row

    async def _exists(self, conn: Conn, contract: Contract, key: str | int) -> bool:
        try:
            return await self._row(conn, contract, key, [contract.target.key]) is not None
        except _MISFITS:  # not a UUID, or a number too large for the column
            return False

    async def _write(
        self,
        conn: Conn,
        contract: Contract,
        key: str | int,
        operation: str,
        args: dict[str, int | str | bool],
    ) -> None:
        if contract.effect:
            values: list[object] = [key]
            changes = []
            for effect in contract.effect:
                values.append(effect.value if effect.arg is None else args[effect.arg])
                column, slot = quote_name(effect.column), f"${len(values)}"
                sign = {"add": "+", "subtract": "-"}.get(effect.op)
                changes.append(
                    f"{column} = t.{column} {sign} {slot}" if sign else f"{column} = {slot}"
                )
            target = contract.target
            changed = await conn.fetch(
                f"update {quote_table(target.table)} as t set {', '.join(changes)} "
                f"where t.{quote_name(target.key)} = $1 returning 1",
                *values,
            )
            if len(changed) != 1:  # a trigger or rule kept the row from changing
                raise asyncpg.RaiseError(f"{target.table}: the update changed {len(changed)} rows")
        if contract.record is not None:
            sources: dict[str, object] = {"$key": key, "$operation_id": operation, **args}
            columns = ", ".join(map(quote_name, contract.record.values))
            slots = ", ".join(f"${i + 1}" for i in range(len(contract.record.values)))
            inserted = await conn.execute(
                f"insert into {quote_table(contract.record.table)} ({columns}) values ({slots})",
                *[sources[source] for source in contract.record.values.values()],
            )
            if inserted != "INSERT 0 1":  # a trigger or rule kept the record out
                raise asyncpg.RaiseError(f"{contract.record.table}: {inserted}")

    async def _key_kind(self, conn: Conn, contract: Contract) -> str:
        kind = self._key_types.get(contract.name)
        if kind is None:
            kind = self._key_types[contract.name] = await key_type(conn, contract)
        return kind

    async def _types(self, conn: Conn, contract: Contract) -> dict[str, str]:
        types = self._column_types.get(contract.name)
        if types is None:
            types = self._column_types[contract.name] = await column_types(conn, contract)
        return types

    async def _key(self, conn: Conn, contract: Contract, stored: str) -> str | int:
        return int(stored) if await self._key_kind(conn, contract) == "integer" else stored

    async def _key_fits(self, conn: Conn, contract: Contract, key: object) -> bool:
        kind = await self._key_kind(conn, contract)
        if kind == "integer":
            return type(key) is int
        return _is_text(key)

    async def _store(
        self,
        conn: Conn,
        contract: Contract,
        key: str | int,
        args: Mapping[str, object],
        *,
        replaces: asyncpg.Record | None = None,
        offered: bool = False,
        limit_s: float | None = None,
    ) -> asyncpg.Record | None:
        """Store a question, or return None if there is no such record. One statement reads the
        facts, tests the rules and keeps both, so all of it describes the same row."""
        question_id = "q_" + secrets.token_urlsafe(16)
        types = await self._types(conn, contract)
        lenient = replaces is not None  # a value that the column no longer knows stays a no
        failing = failing_sql(contract, types, "v.args", "v.fixed", lenient=lenient)
        key_column = quote_name(contract.target.key)
        stored = await conn.fetchrow(
            "insert into epoch.questions (question_id, case_id, principal, contract, "
            "contract_digest, target_key, args, seen, failing, offers, answer_by) "
            f"select $2, $3, $4, $5, $6, t.{key_column}::text, v.args, "
            f"(select to_jsonb({_ROW}) from (select {_columns(contract.show)}) as {_ROW}), "
            # Only an offer that the agent can act on counts.
            "r.failing, $9::int + ($10 and r.failing = '{}')::int, "
            "now() + make_interval(mins => $11) "
            f"from {quote_table(contract.target.table)} as t "
            "cross join (select $7::jsonb as args, $8::jsonb as fixed) as v "
            f"cross join lateral (select {failing} as failing) as r "
            f"where t.{key_column} = $1 returning question_id, seen, failing",
            key,
            question_id,
            question_id if replaces is None else replaces["case_id"],
            self._principal,
            contract.name,
            contract.digest(),
            args,
            fixed_values(contract),
            0 if replaces is None else replaces["offers"],
            offered,
            contract.follow_up.answer_within_minutes,
            timeout=limit_s,
        )
        if stored is not None and replaces is not None:
            await conn.execute(
                "update epoch.questions set successor = $2 where question_id = $1",
                replaces["question_id"],
                question_id,
            )
        return stored
