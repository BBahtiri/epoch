import json

import pytest
from helpers import sql

from epoch_gate.contract import parse_contract
from epoch_gate.gate import Gate
from epoch_gate.outcome import ReadResult

NOT_FOUND = ReadResult(found=False, facts={}, receipt_id=None)


async def test_read_returns_facts_and_receipt(pool, contracts):
    r = await Gate(pool, contracts, "a").read("refund_reserve", "ord-7")
    assert r.facts == {
        "remaining_minor": 10000,
        "currency": "USD",
        "status": "delivered",
        "hold": False,
    }
    assert r.receipt_id.startswith("rcpt_")


async def test_missing_record_has_no_receipt(pool, contracts):
    assert await Gate(pool, contracts, "a").read("refund_reserve", "nope") == NOT_FOUND
    assert await pool.fetchval("select count(*) from epoch.receipts") == 0


@pytest.mark.parametrize("key", [7, "a\x00b", "\ud800"])
async def test_a_key_that_cannot_exist_is_not_found(pool, contracts, key):
    assert await Gate(pool, contracts, "a").read("refund_reserve", key) == NOT_FOUND


async def test_decimal_and_time_are_json_safe(pool, typed):
    r = await Gate(pool, typed, "a").read("refund_reserve", "ord-7")
    assert r.facts["rate"] == "1.10"
    assert r.facts["updated_at"] == "2026-12-01T12:00:00+00:00"
    json.dumps(r.facts)


def _numbered(table: str):
    contract = parse_contract(
        {
            "name": "t",
            "description": "d",
            "target": {"table": table, "key": "id"},
            "show": ["n"],
            "effect": [{"column": "n", "op": "set", "value": 1}],
        }
    )
    return {"t": contract}


async def test_integer_keys(pool):
    await sql("create table shop.a (id integer primary key, n bigint)")
    await sql("insert into shop.a values (5, 9)")
    g = Gate(pool, _numbered("shop.a"), "a")
    assert (await g.read("t", 5)).facts == {"n": 9}
    for key in ("5", 2**40, True):
        assert await g.read("t", key) == NOT_FOUND


async def test_receipt_keeps_the_database_spelling_of_the_key(pool):
    # Two spellings of one UUID must count as one record for the duplicate check.
    await sql("create table shop.b (id uuid primary key, n bigint)")
    await sql("insert into shop.b values ('0a000000-0000-0000-0000-00000000000f', 1)")
    g = Gate(pool, _numbered("shop.b"), "a")
    assert (await g.read("t", "0A000000-0000-0000-0000-00000000000F")).found
    key = await pool.fetchval("select target_key from epoch.receipts")
    assert key == "0a000000-0000-0000-0000-00000000000f"
    assert await g.read("t", "not-a-uuid") == NOT_FOUND


async def test_columns_named_like_the_queries_aliases(pool):
    await sql("create table shop.c (id integer primary key, s text, t text)")
    await sql("insert into shop.c values (1, 'x', 'y')")
    contract = parse_contract(
        {
            "name": "c",
            "description": "d",
            "target": {"table": "shop.c", "key": "id"},
            "show": ["s", "t"],
            "effect": [{"column": "s", "op": "set", "value": "z"}],
        }
    )
    assert (await Gate(pool, {"c": contract}, "a").read("c", 1)).facts == {"s": "x", "t": "y"}
