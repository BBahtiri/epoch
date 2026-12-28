"""Handing a reopened question to an agent: one at a time, three times at most, one write."""

import asyncio

import pytest
from conftest import RAW
from helpers import (
    answered,
    ask,
    fail_at,
    locked_by_another_system,
    refund,
    refunds,
    sql,
    states,
    time_passes,
)
from mcp import Client

from epoch_gate.contract import parse_contract
from epoch_gate.gate import Gate
from epoch_gate.server import build_server
from epoch_gate.watch import Watcher

C = "refund_reserve"
HOLD = "update shop.orders set hold = true"
FREE = "update shop.orders set hold = false"


async def reopen(pool, contracts, keys=("ord-7",)):
    """Agent a is told no for each order. Then the hold goes, and the rules pass for 11 minutes."""
    await sql(HOLD)
    gate = Gate(pool, contracts, "a")
    asked = [(await ask(gate, key=key)).question_id for key in keys]
    await sql(FREE)
    watcher = Watcher(pool, contracts)
    await watcher.check()
    await time_passes(pool, 11)
    assert (await watcher.check())[C].reopened == len(keys)
    return gate, asked


async def test_the_agent_gets_the_question_back_and_writes_once(pool, contracts):
    g, [old] = await reopen(pool, contracts)
    assert not (await Gate(pool, contracts, "b").reopened(C)).found  # b never asked
    r = await g.reopened(C)
    assert (r.found, r.key, r.args) == (True, "ord-7", {"amount_minor": 7000})
    assert r.facts["hold"] is False and r.question_id != old and r.first_asked_at
    assert await states(pool) == ["offered"] and not (await g.reopened(C)).found
    assert (await g.commit(C, old)).code == "QUESTION_REPLACED"
    assert (await g.commit(C, r.question_id)).status == "COMMITTED"
    assert await refunds(pool) == [7000] and await states(pool) == ["written"]


async def test_a_crashed_agent_is_asked_again_three_times_at_most(pool, contracts):
    g, _ = await reopen(pool, contracts)
    seen = []
    for _ in range(3):
        seen.append((await g.reopened(C)).question_id)
        assert not (await g.reopened(C)).found
        await time_passes(pool, 31)
    assert len(set(seen)) == 3 and not (await g.reopened(C)).found
    assert await states(pool) == ["given_up"]
    out = [await g.commit(C, question) for question in seen]  # they all come back to life
    assert [o.code for o in out] == ["QUESTION_REPLACED", "QUESTION_REPLACED", "OK"]
    assert await refunds(pool) == [7000]


@pytest.mark.parametrize("reason", ["customer_withdrew", "other", "blocked"])
async def test_a_closed_loan_is_not_offered_again(pool, contracts, reason):
    g, _ = await reopen(pool, contracts)
    await g.close(C, (await g.reopened(C)).question_id, reason)
    await time_passes(pool, 31)
    assert not (await g.reopened(C)).found


async def test_ten_questions_and_twenty_sessions(pool, contracts):
    keys = [f"x{i}" for i in range(10)]
    for key in keys:
        await sql(f"insert into shop.orders values ('{key}', 9000, 9000, 'USD', 'delivered')")
    g, _ = await reopen(pool, contracts, keys)
    got = [r.key for r in await asyncio.gather(*[g.reopened(C) for _ in range(20)]) if r.found]
    while (r := await g.reopened(C)).found:  # a busy moment may leave some for the next call
        got.append(r.key)
    assert sorted(got) == keys


async def test_a_rule_that_fails_again_before_pickup(pool, contracts):
    g, _ = await reopen(pool, contracts)
    await sql(HOLD)
    assert not (await g.reopened(C)).found and await states(pool) == ["blocked"]
    await sql(FREE)
    w = Watcher(pool, contracts)
    await w.check()
    await time_passes(pool, 11)
    assert (await w.check())[C].reopened == 1 and (await g.reopened(C)).found


async def test_a_record_deleted_before_pickup(pool, contracts):
    g, _ = await reopen(pool, contracts)
    await sql("delete from shop.orders")
    assert not (await g.reopened(C)).found and await states(pool) == ["blocked"]


@pytest.mark.parametrize("lent_before", [False, True])
async def test_a_question_that_a_new_contract_forbids_is_not_offered(pool, contracts, lent_before):
    g, _ = await reopen(pool, contracts)
    if lent_before:
        assert (await g.reopened(C)).found
        await time_passes(pool, 31)
    small = {"amount_minor": {"type": "integer", "minimum": 1, "maximum": 5000}}
    g = Gate(pool, {C: parse_contract({**RAW, "args": small})}, "a")
    assert not (await answered(g.reopened(C))).result().found
    assert await states(pool) == ["blocked"]


async def test_a_value_that_its_column_no_longer_knows_does_not_block_the_others(pool):
    await sql("create type shop.mood as enum ('good', 'bad', 'awful')")
    await sql("create table shop.a (id int primary key, mood shop.mood, n int)")
    await sql("insert into shop.a values (1, 'good', 1), (2, 'good', 1)")
    rule = {"code": "M", "column": "mood", "op": "eq", "arg": "mood"}
    contract = parse_contract(
        {
            "name": "t",
            "description": "d",
            "target": {"table": "shop.a", "key": "id"},
            "show": ["n"],
            "args": {"mood": {"type": "string"}},
            "require": [rule],
            "effect": [{"column": "n", "op": "set", "value": 2}],
        }
    )
    g = Gate(pool, {"t": contract}, "a")
    first = await g.ask("t", 1, {"mood": "awful"})
    await g.ask("t", 2, {"mood": "good"})
    await sql("update epoch.questions set reopened_at = now(), failing = '{M}'")
    await sql("alter type shop.mood rename value 'awful' to 'poor'")
    r = await g.reopened("t")
    assert (r.found, r.key) == (True, 2) and not (await g.reopened("t")).found
    assert (await g.commit("t", first.question_id)).code == "QUESTION_REPLACED"


async def test_a_loan_that_is_refused_again_keeps_its_count(pool, contracts):
    g, _ = await reopen(pool, contracts)
    r = await g.reopened(C)
    await sql("update shop.orders set remaining_minor = 100")
    assert (await g.commit(C, r.question_id)).code == "LIMIT"
    await sql("update shop.orders set remaining_minor = 10000")
    w = Watcher(pool, contracts)
    await w.check()
    await time_passes(pool, 11)
    assert (await w.check())[C].reopened == 1 and (await g.reopened(C)).found
    assert await pool.fetchval("select max(offers) from epoch.questions") == 2


async def test_a_locked_table_does_not_hold_a_pickup_forever(pool, contracts):
    await reopen(pool, contracts)
    g = Gate(pool, contracts, "a", lock_timeout_ms=200)
    async with locked_by_another_system("lock table shop.orders in access exclusive mode"):
        assert (await answered(g.reopened(C), 2)).exception() is not None
    assert (await g.reopened(C)).found


async def test_a_failure_during_pickup_loses_nothing(pool, contracts):
    await reopen(pool, contracts)
    g = Gate(pool, contracts, "a", fault=fail_at("picked", ConnectionResetError(), 1))
    with pytest.raises(ConnectionResetError):
        await g.reopened(C)
    assert (await g.reopened(C)).found


async def test_paid_by_someone_else_after_the_pickup(pool, contracts):
    g, _ = await reopen(pool, contracts)
    r = await g.reopened(C)
    await refund(Gate(pool, contracts, "b"), 100)
    await time_passes(pool, 20)  # beyond the normal duplicate window
    o = await g.commit(C, r.question_id)
    assert (o.status, o.code) == ("CONFLICT", "POSSIBLE_DUPLICATE")
    assert (await g.commit(C, r.question_id, o.duplicate_of)).status == "COMMITTED"


async def test_the_reopened_tool(pool, contracts):
    g, _ = await reopen(pool, contracts)
    async with Client(build_server(g, dict.fromkeys(contracts, "string"))) as c:
        bad = await c.call_tool("refund_reserve_reopened", {"order_id": "ord-7"})
        assert bad.structured_content["code"] == "INVALID_ARGS"
        first = await c.call_tool("refund_reserve_reopened", {})
        again = await c.call_tool("refund_reserve_reopened", {})
    assert first.is_error is False and first.structured_content["args"] == {"amount_minor": 7000}
    assert again.is_error is False and again.structured_content["found"] is False
