import asyncio

import pytest
from conftest import RAW
from helpers import sql

from epoch_gate.catalog import check_contract, key_type
from epoch_gate.contract import parse_contract
from epoch_gate.db import create_pool, install, quote_name, quote_table


def test_names_are_quoted():
    assert quote_table("shop.orders") == '"shop"."orders"'
    assert quote_name('a"b') == '"a""b"'


async def test_install_twice_is_safe(pool):
    async with pool.acquire() as c:
        await install(c)
        await install(c)
        assert await c.fetchval("select count(*) from epoch.operations") == 0


async def test_servers_starting_together_can_all_install(shop):
    pool = await create_pool(shop, max_size=10)

    async def one() -> None:
        async with pool.acquire() as c:
            await install(c)

    try:
        await asyncio.gather(*[one() for _ in range(10)])
    finally:
        await pool.close()


async def test_session_time_zone_is_utc(pool):
    async with pool.acquire() as c:
        assert await c.fetchval("show timezone") == "UTC"
    async with pool.acquire() as c:  # still UTC after the pool reset the connection
        assert await c.fetchval("show timezone") == "UTC"


async def test_example_contract_matches_database(pool, contracts):
    async with pool.acquire() as c:
        assert await check_contract(c, contracts["refund_reserve"]) == []
        assert await key_type(c, contracts["refund_reserve"]) == "string"


def _with(change):
    return parse_contract({**RAW, **change})


@pytest.mark.parametrize(
    "change, problem",
    [
        ({"target": {"table": "shop.nope", "key": "order_id"}}, "table shop.nope does not exist"),
        (
            {"show": ["remaining_minor", "currency", "status", "hold", "nope"]},
            "column shop.orders.nope does not exist",
        ),
        ({"target": {"table": "shop.orders", "key": "status"}}, "shop.orders.status is not unique"),
        (
            {"target": {"table": "shop.orders", "key": "total_minor"}},
            "shop.orders.total_minor is not unique",
        ),
        (
            {"record": {"table": "shop.refunds", "values": {"nope": "$key"}}},
            "column shop.refunds.nope does not exist",
        ),
        (
            {"require": [{"code": "X", "column": "status", "op": "gte", "arg": "amount_minor"}]},
            "shop.orders.status (text) does not take an integer",
        ),
        (
            {"require": [{"code": "X", "column": "rate", "op": "eq", "value": "high"}]},
            "shop.orders.rate (numeric) does not take text",
        ),
        (
            {"record": {"table": "shop.refunds", "values": {"amount_minor": "$operation_id"}}},
            "shop.refunds.amount_minor (int8) does not take text",
        ),
    ],
)
async def test_mismatch_is_reported(pool, change, problem):
    async with pool.acquire() as c:
        assert problem in await check_contract(c, _with(change))


async def test_float_columns_are_refused(pool):
    await sql("alter table shop.orders add column score double precision")
    change = {"require": [{"code": "X", "column": "score", "op": "gte", "value": 1}]}
    async with pool.acquire() as c:
        assert "shop.orders.score (float8) does not take an integer" in await check_contract(
            c, _with(change)
        )


async def test_missing_ledger_is_reported(shop, contracts):
    pool = await create_pool(shop)
    try:
        async with pool.acquire() as c:
            assert "the epoch schema is missing: run `epoch-gate init`" in await check_contract(
                c, contracts["refund_reserve"]
            )
    finally:
        await pool.close()


async def test_missing_privileges_are_reported(pool, contracts):
    role = "epoch_test_reader"
    await sql(f"drop role if exists {role}")
    await sql(f"create role {role}")
    try:
        await sql(f"grant usage on schema shop to {role}")
        await sql(f"grant select on shop.orders to {role}")
        async with pool.acquire() as c, c.transaction():
            await c.execute(f"set local role {role}")
            problems = await check_contract(c, contracts["refund_reserve"])
        assert "no UPDATE privilege on shop.orders.remaining_minor" in problems
        assert "no INSERT privilege on shop.refunds.order_id" in problems
        assert not any("SELECT privilege on shop.orders" in p for p in problems)
        assert "no INSERT privilege on epoch.questions" in problems
    finally:
        await sql(f"drop owned by {role}")
        await sql(f"drop role {role}")


async def test_integer_and_uuid_keys(pool):
    await sql("create table shop.a (id bigint primary key, n bigint)")
    await sql("create table shop.b (id uuid primary key, n bigint)")
    await sql("create table shop.d (id timestamptz primary key, n bigint)")
    base = {
        "name": "t",
        "description": "d",
        "show": ["n"],
        "effect": [{"column": "n", "op": "set", "value": 1}],
    }
    async with pool.acquire() as c:
        for table, expected in (("shop.a", "integer"), ("shop.b", "string")):
            contract = parse_contract({**base, "target": {"table": table, "key": "id"}})
            assert await key_type(c, contract) == expected
        bad = parse_contract({**base, "target": {"table": "shop.d", "key": "id"}})
        assert "shop.d.id must be text, varchar, uuid or an integer" in await check_contract(c, bad)
