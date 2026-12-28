"""A question is stored with its amount, its facts and every rule that fails."""

import json

import pytest
from conftest import RAW
from helpers import ask, refund, refunds, sql

from epoch_gate.contract import InvalidArgs, parse_contract
from epoch_gate.gate import Gate

C = "refund_reserve"


async def test_a_yes(pool, contracts):
    q = await ask(Gate(pool, contracts, "a"), 7000)
    assert (q.found, q.allowed, q.failing) == (True, True, [])
    assert q.facts == {
        "remaining_minor": 10000,
        "currency": "USD",
        "status": "delivered",
        "hold": False,
    }
    assert q.question_id.startswith("q_") and q.message.startswith("The rules allow this.")


async def test_a_no_keeps_the_amount_and_every_reason(pool, contracts):
    await sql("update shop.orders set hold = true, remaining_minor = 100")
    q = await ask(Gate(pool, contracts, "a"), 7000)
    assert (q.allowed, q.failing) == (False, ["HOLD", "LIMIT"])
    row = await pool.fetchrow("select * from epoch.questions")
    assert (row["question_id"], row["case_id"]) == (q.question_id, q.question_id)
    assert row["args"] == {"amount_minor": 7000} and row["failing"] == ["HOLD", "LIMIT"]
    assert row["seen"]["remaining_minor"] == 100 and await refunds(pool) == []


async def test_a_cap_counts_as_a_reason(pool, contracts):
    g = Gate(pool, contracts, "a")
    q = await ask(g, 10001, "refund_capped")
    assert q.failing == ["CAP"] and "comes back" not in q.message  # caps are not watched
    assert (await ask(g, 10000, "refund_capped")).allowed


@pytest.mark.parametrize("key", ["nope", 7, "a\x00b", "\ud800"])
async def test_an_unknown_record_is_not_stored(pool, contracts, key):
    q = await ask(Gate(pool, contracts, "a"), key=key)
    assert (q.found, q.allowed, q.question_id) == (False, False, None)
    assert await pool.fetchval("select count(*) from epoch.questions") == 0


@pytest.mark.parametrize("amount", [True, 0, "100", 2**63])
async def test_bad_arguments_are_not_stored(pool, contracts, amount):
    with pytest.raises(InvalidArgs):
        await ask(Gate(pool, contracts, "a"), amount)
    assert await pool.fetchval("select count(*) from epoch.questions") == 0


async def test_a_text_that_its_column_cannot_hold(pool):
    await sql("create type shop.mood as enum ('good', 'bad')")
    await sql("create table shop.a (id uuid primary key, mood shop.mood, n bigint)")
    await sql("insert into shop.a values ('0a000000-0000-0000-0000-00000000000f', 'good', 1)")
    c = parse_contract(
        {
            "name": "t",
            "description": "d",
            "target": {"table": "shop.a", "key": "id"},
            "show": ["n"],
            "args": {"mood": {"type": "string"}},
            "require": [{"code": "M", "column": "mood", "op": "eq", "arg": "mood"}],
            "effect": [{"column": "n", "op": "set", "value": 2}],
        }
    )
    g = Gate(pool, {"t": c}, "a")
    key = "0A000000-0000-0000-0000-00000000000F"
    assert (await g.ask("t", key, {"mood": "bad"})).failing == ["M"]
    with pytest.raises(InvalidArgs):
        await g.ask("t", key, {"mood": "awful"})
    assert not (await g.ask("t", "not-a-uuid", {"mood": "good"})).found
    assert await pool.fetchval("select target_key from epoch.questions") == key.lower()


async def test_the_write_takes_the_amount_from_the_question(pool, contracts):
    g = Gate(pool, contracts, "a")
    q = await ask(g, 7000)
    o = await g.commit(C, q.question_id)
    assert (o.status, o.code) == ("COMMITTED", "OK") and await refunds(pool) == [7000]
    assert (await g.commit(C, q.question_id)).replayed
    o = await g.commit(C, q.question_id, "something-else")
    assert (o.status, o.code, o.question_id) == ("CONFLICT", "QUESTION_USED", None)
    assert await refunds(pool) == [7000]


async def test_a_refused_write_names_every_reason(pool, contracts):
    g = Gate(pool, contracts, "a")
    q = await ask(g, 7000)
    await sql("update shop.orders set remaining_minor = 100")
    o = await g.commit(C, q.question_id)
    assert (o.status, o.code, o.failing) == ("REJECTED", "LIMIT", ["LIMIT"])
    assert await pool.fetchval("select failing from epoch.questions") == ["LIMIT"]


async def test_a_changed_fact_moves_the_case_to_a_new_question(pool, contracts):
    g = Gate(pool, contracts, "a")
    old = await ask(g, 7000)
    await sql("update shop.orders set hold = true")
    o = await g.commit(C, old.question_id)
    assert (o.status, o.code, o.failing) == ("CONFLICT", "STALE", ["HOLD"])
    assert o.changed == {"hold": {"seen": False, "now": True}}
    rows = await pool.fetch("select * from epoch.questions order by created_at")
    assert [r["case_id"] for r in rows] == [old.question_id] * 2
    assert [r["successor"] for r in rows] == [o.question_id, None]
    await sql("update shop.orders set hold = false")
    assert (await g.commit(C, old.question_id, "x")).code == "QUESTION_REPLACED"
    assert (await g.commit(C, o.question_id)).code == "STALE"  # the hold has gone since
    assert await refunds(pool) == []


async def test_a_possible_duplicate_is_confirmed_with_the_same_question(pool, contracts):
    g = Gate(pool, contracts, "a")
    first = await refund(g, 3000)
    q = await ask(g, 3000)
    o = await g.commit(C, q.question_id)
    assert (o.code, o.duplicate_of) == ("POSSIBLE_DUPLICATE", first.operation_id)
    assert o.question_id == q.question_id
    assert (await g.commit(C, q.question_id, "wrong")).code == "POSSIBLE_DUPLICATE"
    assert (await g.commit(C, q.question_id, o.duplicate_of)).status == "COMMITTED"
    assert await refunds(pool) == [3000, 3000]


async def test_a_new_follow_up_time_is_not_a_new_rule(pool, contracts):
    q = await ask(Gate(pool, contracts, "a"), 100)
    patient = parse_contract({**RAW, "follow_up": {"answer_within_minutes": 60}})
    assert (await Gate(pool, {C: patient}, "a").commit(C, q.question_id)).status == "COMMITTED"


async def test_a_new_contract_does_not_write_amounts_that_it_forbids(pool, contracts):
    q = await ask(Gate(pool, contracts, "a"), 7000)
    small = {"amount_minor": {"type": "integer", "minimum": 1, "maximum": 50}}
    g = Gate(pool, {C: parse_contract({**RAW, "args": small})}, "a")
    o = await g.commit(C, q.question_id)
    assert (o.status, o.code, o.question_id) == ("CONFLICT", "QUESTION_OUTDATED", None)
    assert await refunds(pool) == []


async def test_decimal_and_time_are_json_safe(pool, typed):
    r = await ask(Gate(pool, typed, "a"), 100)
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
    assert (await g.ask("t", 5, {})).facts == {"n": 9}
    for key in ("5", 2**40, True):
        assert not (await g.ask("t", key, {})).found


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
    assert (await Gate(pool, {"c": contract}, "a").ask("c", 1, {})).facts == {"s": "x", "t": "y"}
