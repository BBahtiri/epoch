"""Connections, Epoch's own tables, and quoting of names taken from contracts."""

from __future__ import annotations

import json
from decimal import Decimal
from functools import partial
from importlib import resources

import asyncpg
from asyncpg.pool import PoolConnectionProxy

type Conn = asyncpg.Connection | PoolConnectionProxy

_load_json = partial(json.loads, parse_float=Decimal)


async def _init(conn: asyncpg.Connection) -> None:
    for type_name in ("json", "jsonb"):
        await conn.set_type_codec(
            type_name, encoder=json.dumps, decoder=_load_json, schema="pg_catalog"
        )


async def create_pool(dsn: str, *, max_size: int = 10) -> asyncpg.Pool:
    # A fixed time zone, so that the same instant always reads as the same text.
    return await asyncpg.create_pool(
        dsn, min_size=1, max_size=max_size, init=_init, server_settings={"timezone": "UTC"}
    )


class OldLedger(Exception):
    """The epoch schema belongs to an older version, and this one cannot use it."""


async def install(conn: Conn) -> None:
    ledger = resources.files("epoch_gate").joinpath("ledger.sql").read_text(encoding="utf-8")
    async with conn.transaction():
        # `if not exists` still collides when two servers install at the same moment.
        await conn.execute("select pg_advisory_xact_lock(hashtext('epoch_gate.install'))")
        # `create table if not exists` would keep the old operations table, and fail later.
        if await conn.fetchval("select to_regclass('epoch.receipts') is not null"):
            raise OldLedger(
                "This database holds the tables of an older Epoch version. Save what you need, "
                'run "drop schema epoch cascade", then run init again.'
            )
        await conn.execute(ledger)


def quote_name(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def quote_table(name: str) -> str:
    schema, _, table = name.partition(".")
    return f"{quote_name(schema)}.{quote_name(table)}"
