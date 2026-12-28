import asyncio

import asyncpg
import helpers
import pytest
from conftest import RAW
from helpers import (
    SilentNetwork,
    answered,
    ask,
    fail_at,
    locked_by_another_system,
    refund,
    refunds,
    sql,
)

from epoch_gate.contract import parse_contract
from epoch_gate.db import create_pool
from epoch_gate.gate import Gate


async def test_identical_call_returns_the_first_outcome(pool, contracts):
    g = Gate(pool, contracts, "a")
    r = await ask(g, 3000)
    out = await asyncio.gather(*[refund(g, 3000, r.question_id) for _ in range(10)])
    assert sum(not o.replayed for o in out) == 1 and len({o.operation_id for o in out}) == 1
    assert {o.status for o in out} == {"COMMITTED"} and await refunds(pool) == [3000]


async def test_a_replayed_conflict_keeps_its_question(pool, contracts):
    g = Gate(pool, contracts, "a")
    r = await ask(g, 100)
    await sql("update shop.orders set status = 'returned'")
    first, again = [await refund(g, 100, r.question_id) for _ in range(2)]
    assert (again.code, again.replayed, again.question_id) == ("STALE", True, first.question_id)
    assert again.changed == first.changed


async def test_a_question_cannot_pay_twice(pool, contracts):
    g = Gate(pool, contracts, "a")
    q = (await ask(g, 3000)).question_id
    out = await asyncio.gather(g.commit("refund_reserve", q), g.commit("refund_reserve", q, "x"))
    assert sorted(o.code for o in out) == ["OK", "QUESTION_USED"]
    assert await refunds(pool) == [3000]


@pytest.mark.parametrize("point, stored", [("before_commit", []), ("after_commit", [3000])])
async def test_lost_connection_is_resolved_by_the_same_call(pool, contracts, point, stored):
    g = Gate(pool, contracts, "a", fault=fail_at(point, ConnectionResetError(), 1))
    r = await ask(g, 3000)
    o = await refund(g, 3000, r.question_id)
    assert (o.status, o.code) == ("ERROR", "OUTCOME_UNKNOWN")
    assert await refunds(pool) == stored
    assert (await refund(g, 3000, r.question_id)).status == "COMMITTED"
    assert await refunds(pool) == [3000]


async def test_a_real_dropped_connection_is_unknown(pool, contracts):
    async def kill(point: str) -> None:
        if point == "before_commit":
            await sql(
                "select pg_terminate_backend(pid) from pg_stat_activity "
                "where state = 'idle in transaction' and datname = current_database()"
            )

    g = Gate(pool, contracts, "a", fault=kill)
    assert (await refund(g, 3000)).code == "OUTCOME_UNKNOWN"
    assert await refunds(pool) == []


async def test_another_principal_may_do_the_same(pool, contracts):
    await refund(Gate(pool, contracts, "a"), 3000)
    assert (await refund(Gate(pool, contracts, "b"), 3000)).status == "COMMITTED"


async def test_the_duplicate_window_ends(pool, contracts):
    g = Gate(pool, contracts, "a")
    await refund(g, 3000)
    await sql("update epoch.operations set created_at = created_at - interval '11 minutes'")
    assert (await refund(g, 3000)).status == "COMMITTED"


async def test_window_zero_switches_the_check_off(pool):
    contract = parse_contract({**RAW, "duplicate_window_minutes": 0})
    g = Gate(pool, {contract.name: contract}, "a")
    await refund(g, 3000)
    assert (await refund(g, 3000)).status == "COMMITTED"


async def test_window_zero_also_holds_for_a_write_that_overtook_this_one(pool):
    # While a commit waits for the row, another one can start later and still finish first.
    contract = parse_contract({**RAW, "duplicate_window_minutes": 0})
    g = Gate(pool, {contract.name: contract}, "a")
    await refund(g, 100)
    await sql("update epoch.operations set created_at = now() + interval '1 minute'")
    assert (await refund(g, 100)).status == "COMMITTED"


async def test_busy_row_can_be_retried(pool, contracts):
    g = Gate(pool, contracts, "a", lock_timeout_ms=200)
    r = await ask(g, 100)
    async with locked_by_another_system():
        o = await refund(g, 100, r.question_id)
        assert (o.status, o.code) == ("ERROR", "BUSY")
    o = await refund(g, 100, r.question_id)
    assert (o.status, o.replayed) == ("COMMITTED", False)


@pytest.mark.parametrize("times, code", [(2, "OK"), (3, "BUSY")])
async def test_deadlock_gets_three_attempts(pool, contracts, times, code):
    error = asyncpg.DeadlockDetectedError("test")
    g = Gate(pool, contracts, "a", fault=fail_at("before_commit", error, times))
    assert (await refund(g, 100)).code == code
    assert await refunds(pool) == ([100] if code == "OK" else [])


async def test_schema_change_after_the_read_is_refused(pool, contracts):
    g = Gate(pool, contracts, "a")
    r = await ask(g, 100)
    await sql("alter table shop.orders drop column hold")
    o = await refund(g, 100, r.question_id)
    assert (o.status, o.code) == ("ERROR", "DB_REFUSED")
    assert await refunds(pool) == []


async def test_a_silent_network_is_answered_not_waited_for(pool, contracts):
    async with SilentNetwork() as network:
        relayed = await create_pool(network.dsn)

        async def fault(point):
            if point == "before_commit":
                network.silent = True

        gate = Gate(relayed, contracts, "a", deadline_s=1, fault=fault)
        try:
            question = (await ask(gate, 100)).question_id
            commit = await answered(refund(gate, 100, question))
            assert commit.result().code == "OUTCOME_UNKNOWN"
            read = await answered(ask(gate, 100))
            assert read.exception() is not None
        finally:
            relayed.terminate()


async def test_a_locked_table_does_not_hold_a_read_forever(pool, contracts):
    gate = Gate(pool, contracts, "a", deadline_s=1)
    async with locked_by_another_system("lock table shop.orders in access exclusive mode"):
        read = await answered(ask(gate, 100))
        assert read.exception() is not None
        await asyncio.sleep(0.3)
        waiting = await pool.fetchval(  # the database must have given up too
            "select count(*) from pg_stat_activity "
            "where datname = current_database() and wait_event_type = 'Lock'"
        )
        assert waiting == 0
    assert (await ask(gate, 100)).found


async def test_no_free_connection_is_busy(pool, contracts):
    one = await create_pool(helpers.DSN, max_size=1)
    try:
        async with one.acquire():
            gate = Gate(one, contracts, "a", deadline_s=0.5)
            commit = await answered(gate.commit("refund_reserve", "q_x"))
            assert commit.result().code == "BUSY"
    finally:
        one.terminate()
