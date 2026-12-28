"""Read facts with a receipt, and write only if they still hold."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import random
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from typing import Any

import asyncpg
from asyncpg.exceptions._base import DataError as ArgumentEncodingError
from asyncpg.exceptions._base import InternalClientError

from .catalog import key_type
from .contract import Contract, InvalidArgs, is_storable_text
from .db import Conn, quote_name, quote_table
from .outcome import Outcome, ReadResult, agent_facts, agent_value, error, outcome

Fault = Callable[[str], Awaitable[None]]

_NOT_FOUND = ReadResult(found=False, facts={}, receipt_id=None)
# No contract can name a column like this, so the alias never hides one.
_ROW = '"epoch row"'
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
_OPERATORS = {"eq": "=", "ne": "<>", "gte": ">=", "lte": "<="}

_log = logging.getLogger("epoch_gate")


class _NoConnection(Exception):
    """No connection within the deadline, so nothing was sent."""


def operation_id(
    principal: str,
    contract: str,
    receipt_id: str,
    args: Mapping[str, object],
    distinct_from: str | None,
) -> str:
    """The same call is the same operation, however often it is sent."""
    parts = [principal, contract, receipt_id, dict(args), distinct_from]
    canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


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

    @property
    def contracts(self) -> Mapping[str, Contract]:
        return self._contracts

    async def read(self, contract: str, key: str | int) -> ReadResult:
        found = self._contracts[contract]
        async with self._connection() as conn:
            if not await self._key_fits(conn, found, key):
                return _NOT_FOUND
            # A limit short of the deadline, so that the database stops waiting too.
            issued = await self._issue_receipt(conn, found, key, limit_s=self._deadline_s / 2)
        if issued is None:
            return _NOT_FOUND
        receipt_id, seen = issued
        return ReadResult(found=True, facts=agent_facts(seen), receipt_id=receipt_id)

    async def commit(
        self,
        contract: str,
        receipt_id: str,
        args: Mapping[str, object],
        distinct_from: str | None = None,
    ) -> Outcome:
        found = self._contracts[contract]
        if type(receipt_id) is not str or not is_storable_text(receipt_id):
            return error("UNKNOWN_RECEIPT")
        if distinct_from is not None and (
            type(distinct_from) is not str or not is_storable_text(distinct_from)
        ):
            return error("INVALID_ARGS")
        try:
            checked = found.validate_args(args)
        except InvalidArgs:
            return error("INVALID_ARGS")
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                result = await self._attempt(found, receipt_id, checked, distinct_from)
                await self._at("after_commit")
                return result
            except _NoConnection:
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

    @contextlib.asynccontextmanager
    async def _connection(self) -> AsyncIterator[Conn]:
        """A pooled connection that is dropped at the deadline. The database's own timeouts
        cannot end a call when the network goes silent, and cancelling would wait as well."""
        try:
            conn = await self._pool.acquire(timeout=self._deadline_s)
        except TimeoutError as failure:
            raise _NoConnection from failure
        watchdog = asyncio.get_running_loop().call_later(self._deadline_s, conn.terminate)
        try:
            yield conn
        finally:
            try:
                with contextlib.suppress(Exception):  # the outcome is settled by now
                    await self._pool.release(conn)
            finally:
                watchdog.cancel()

    async def _at(self, point: str) -> None:
        """Where tests make things go wrong."""
        if self._fault is not None:
            await self._fault(point)

    async def _attempt(
        self,
        contract: Contract,
        receipt_id: str,
        args: dict[str, int | str | bool],
        distinct_from: str | None,
    ) -> Outcome:
        """One transaction: check, write and record the outcome, or none of them."""
        operation = operation_id(self._principal, contract.name, receipt_id, args, distinct_from)
        async with self._connection() as conn, conn.transaction(isolation="read_committed"):
            await conn.execute(
                f"set local lock_timeout = {int(self._lock_timeout_ms)}; "
                "set local statement_timeout = 5000"
            )
            receipt = await conn.fetchrow(
                "select contract_digest, target_key, seen from epoch.receipts "
                "where receipt_id = $1 and principal = $2 and contract = $3",
                receipt_id,
                self._principal,
                contract.name,
            )
            if receipt is None:
                return error("UNKNOWN_RECEIPT")
            claimed = await conn.fetchval(
                "insert into epoch.operations (operation_id, receipt_id, principal, contract, "
                "target_key, args, status, code, result) "
                "values ($1, $2, $3, $4, $5, $6, 'PENDING', '', '{}') "
                "on conflict (operation_id) do nothing returning operation_id",
                operation,
                receipt_id,
                self._principal,
                contract.name,
                receipt["target_key"],
                args,
            )
            if claimed is None:  # this exact call already ran: hand back what it got
                first = await conn.fetchval(
                    "select result from epoch.operations where operation_id = $1", operation
                )
                return Outcome(**first, replayed=True)
            result = await self._decide(
                conn, contract, receipt_id, receipt, operation, args, distinct_from
            )
            await conn.execute(
                "update epoch.operations set status = $2, code = $3, result = $4 "
                "where operation_id = $1",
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
        receipt_id: str,
        receipt: asyncpg.Record,
        operation: str,
        args: dict[str, int | str | bool],
        distinct_from: str | None,
    ) -> Outcome:
        kind = await self._key_kind(conn, contract)
        key: str | int = receipt["target_key"]
        if kind == "integer":
            key = int(key)
        needed = [*contract.show, *contract.guard]
        # A cap counts child rows, so inserting one elsewhere has to wait. Only FOR UPDATE
        # conflicts with the key-share lock that the child's foreign key takes.
        lock = "for update" if contract.caps else "for no key update"
        row = await self._row(conn, contract, key, needed, lock=lock)
        if row is None:
            return outcome("REJECTED", "NOT_FOUND", operation_id=operation)
        current = agent_facts({column: row[column] for column in contract.show})
        # The row is locked, so any other write with this receipt has committed by now.
        if await conn.fetchval(
            "select exists (select 1 from epoch.operations "
            "where receipt_id = $1 and status = 'COMMITTED')",
            receipt_id,
        ):
            return await self._conflict(conn, contract, key, "RECEIPT_USED", operation, current)
        if receipt["contract_digest"] != contract.digest():
            return await self._conflict(conn, contract, key, "CONTRACT_CHANGED", operation, current)
        seen = receipt["seen"]
        if any(not _same(seen[column], row[column]) for column in contract.guard):
            changed = {
                column: {"seen": agent_value(seen[column]), "now": agent_value(row[column])}
                for column in contract.show
                if not _same(seen[column], row[column])
            }
            return await self._conflict(conn, contract, key, "STALE", operation, current, changed)
        earlier = await self._same_recent_write(conn, contract, receipt["target_key"], args)
        if earlier is not None and earlier != distinct_from:
            return await self._conflict(
                conn, contract, key, "POSSIBLE_DUPLICATE", operation, current, duplicate_of=earlier
            )
        broken = await self._broken_rule(conn, contract, key, args) or await self._broken_cap(
            conn, contract, key, args
        )
        if broken is not None:
            return outcome("REJECTED", broken, operation_id=operation, current=current)
        await self._write(conn, contract, key, operation, args)
        after = await self._row(conn, contract, key, contract.show)
        return outcome("COMMITTED", "OK", operation_id=operation, current=agent_facts(after or {}))

    async def _conflict(
        self,
        conn: Conn,
        contract: Contract,
        key: str | int,
        code: str,
        operation: str,
        current: dict[str, Any],
        changed: dict[str, Any] | None = None,
        duplicate_of: str | None = None,
    ) -> Outcome:
        """A conflict comes with a new receipt, so the agent can decide again at once."""
        issued = await self._issue_receipt(conn, contract, key)
        return outcome(
            "CONFLICT",
            code,
            operation_id=operation,
            current=current,
            changed=changed,
            receipt_id=issued[0] if issued else None,
            duplicate_of=duplicate_of,
        )

    async def _same_recent_write(
        self,
        conn: Conn,
        contract: Contract,
        target_key: str,
        args: dict[str, int | str | bool],
    ) -> str | None:
        """The latest identical write by this principal inside the contract's window."""
        if not contract.duplicate_window_minutes:
            return None
        earlier: str | None = await conn.fetchval(
            "select operation_id from epoch.operations "
            "where principal = $1 and contract = $2 and target_key = $3 and args = $4 "
            "and status = 'COMMITTED' and created_at > now() - make_interval(mins => $5) "
            "order by created_at desc limit 1",
            self._principal,
            contract.name,
            target_key,
            args,
            contract.duplicate_window_minutes,
        )
        return earlier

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

    async def _broken_rule(
        self,
        conn: Conn,
        contract: Contract,
        key: str | int,
        args: dict[str, int | str | bool],
    ) -> str | None:
        """The code of the first rule the locked row breaks. NULL breaks every rule."""
        target = contract.target
        for rule in contract.require:
            operand = rule.value if rule.arg is None else args[rule.arg]
            holds = await conn.fetchval(
                f"select (t.{quote_name(rule.column)} {_OPERATORS[rule.op]} $2) is true "
                f"from {quote_table(target.table)} as t where t.{quote_name(target.key)} = $1",
                key,
                operand,
            )
            if not holds:
                return rule.code
        return None

    async def _broken_cap(
        self,
        conn: Conn,
        contract: Contract,
        key: str | int,
        args: dict[str, int | str | bool],
    ) -> str | None:
        """The code of the first cap this write would exceed."""
        target = contract.target
        for cap in contract.caps:
            # A new statement, so under READ COMMITTED it sees everything committed
            # before the row lock was granted.
            holds = await conn.fetchval(
                f"select (coalesce((select sum(c.{quote_name(cap.sum)}) "
                f"from {quote_table(cap.table)} as c where c.{quote_name(cap.match)} = $2), 0) "
                f"+ $3::numeric <= t.{quote_name(cap.max_column)}) is true "
                f"from {quote_table(target.table)} as t where t.{quote_name(target.key)} = $1",
                key,
                key,
                args[cap.arg],
            )
            if not holds:
                return cap.code
        return None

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

    async def _key_fits(self, conn: Conn, contract: Contract, key: object) -> bool:
        kind = await self._key_kind(conn, contract)
        if kind == "integer":
            return type(key) is int
        return type(key) is str and is_storable_text(key)

    async def _issue_receipt(
        self, conn: Conn, contract: Contract, key: str | int, *, limit_s: float | None = None
    ) -> tuple[str, dict[str, Any]] | None:
        """Store what the agent is about to be shown, in one statement with reading it."""
        receipt_id = "rcpt_" + secrets.token_urlsafe(16)
        key_column = quote_name(contract.target.key)
        statement = (
            "insert into epoch.receipts "
            "(receipt_id, principal, contract, contract_digest, target_key, seen) "
            f"select $2, $3, $4, $5, t.{key_column}::text, "
            f"(select to_jsonb({_ROW}) from (select {_columns(contract.show)}) as {_ROW}) "
            f"from {quote_table(contract.target.table)} as t where t.{key_column} = $1 "
            "returning seen"
        )
        try:
            seen = await conn.fetchval(
                statement,
                key,
                receipt_id,
                self._principal,
                contract.name,
                contract.digest(),
                timeout=limit_s,
            )
        except (ArgumentEncodingError, asyncpg.DataError):
            return None  # not a UUID, or a number too large for the column: no such record
        return None if seen is None else (receipt_id, seen)
