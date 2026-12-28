"""Read facts with a receipt, and write only if they still hold."""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import asyncpg
from asyncpg.exceptions._base import DataError as ArgumentEncodingError

from .catalog import key_type
from .contract import Contract, is_storable_text
from .db import Conn, quote_name, quote_table
from .outcome import ReadResult, agent_facts

Fault = Callable[[str], Awaitable[None]]

_NOT_FOUND = ReadResult(found=False, facts={}, receipt_id=None)


class Gate:
    def __init__(
        self,
        pool: asyncpg.Pool,
        contracts: Mapping[str, Contract],
        principal: str,
        *,
        lock_timeout_ms: int = 2000,
        fault: Fault | None = None,
    ) -> None:
        self._pool = pool
        self._contracts = dict(contracts)
        self._principal = principal
        self._lock_timeout_ms = lock_timeout_ms
        self._fault = fault
        self._key_types: dict[str, str] = {}

    @property
    def contracts(self) -> Mapping[str, Contract]:
        return self._contracts

    async def read(self, contract: str, key: str | int) -> ReadResult:
        found = self._contracts[contract]
        async with self._pool.acquire() as conn:
            if not await self._key_fits(conn, found, key):
                return _NOT_FOUND
            issued = await self._issue_receipt(conn, found, key)
        if issued is None:
            return _NOT_FOUND
        receipt_id, seen = issued
        return ReadResult(found=True, facts=agent_facts(seen), receipt_id=receipt_id)

    async def _key_fits(self, conn: Conn, contract: Contract, key: object) -> bool:
        kind = self._key_types.get(contract.name)
        if kind is None:
            kind = self._key_types[contract.name] = await key_type(conn, contract)
        if kind == "integer":
            return type(key) is int
        return type(key) is str and is_storable_text(key)

    async def _issue_receipt(
        self, conn: Conn, contract: Contract, key: str | int
    ) -> tuple[str, dict[str, Any]] | None:
        """Store what the agent is about to be shown, in one statement with reading it."""
        receipt_id = "rcpt_" + secrets.token_urlsafe(16)
        key_column = quote_name(contract.target.key)
        shown = ", ".join(f"t.{quote_name(column)}" for column in contract.show)
        statement = (
            "insert into epoch.receipts "
            "(receipt_id, principal, contract, contract_digest, target_key, seen) "
            f"select $2, $3, $4, $5, t.{key_column}::text, "
            f"(select to_jsonb(s) from (select {shown}) as s) "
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
            )
        except (ArgumentEncodingError, asyncpg.DataError):
            return None  # not a UUID, or a number too large for the column: no such record
        return None if seen is None else (receipt_id, seen)
