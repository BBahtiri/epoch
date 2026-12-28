"""Which refusals reopen, and when."""

import asyncio
import os
import signal
import sys
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import pytest
from conftest import RAW, SHOP
from helpers import (
    SilentNetwork,
    answered,
    ask,
    locked_by_another_system,
    refund,
    refunds,
    sql,
    states,
    time_passes,
)

from epoch_gate.__main__ import main
from epoch_gate.catalog import check_contract
from epoch_gate.contract import parse_contract
from epoch_gate.db import create_pool
from epoch_gate.gate import Gate
from epoch_gate.watch import Checked, Watcher

C = "refund_reserve"
HOLD = "update shop.orders set hold = true"
FREE = "update shop.orders set hold = false"
WATCH_GRANTS = (
    "grant usage on schema shop, epoch to {role}; grant select on shop.orders to {role};"
    "grant select, update, delete on epoch.questions, epoch.operations to {role}"
)


@pytest.fixture
async def blocked(pool, contracts):
    """ord-7 is on hold, and agent a was told no."""
    await sql(HOLD)
    gate = Gate(pool, contracts, "a")
    assert (await ask(gate)).failing == ["HOLD"]
    return gate


@pytest.fixture
async def watch_role(pool):
    role = "epoch_test_watch"
    await sql(f"drop role if exists {role}")
    await sql(f"create role {role} login password 'watch'")
    yield role
    await sql(f"drop owned by {role}")
    await sql(f"drop role {role}")


@asynccontextmanager
async def own_pool(dsn, role):
    server = urlsplit(dsn)
    host = server.netloc.rpartition("@")[2]
    own = await create_pool(server._replace(netloc=f"{role}:watch@{host}").geturl())
    try:
        yield own
    finally:
        await own.close()


async def settle(pool, watcher, minutes=11):
    """One check, a pause, another check."""
    await watcher.check()
    await time_passes(pool, minutes)
    return (await watcher.check())[C]


async def test_a_no_reopens_once_every_rule_has_passed_long_enough(pool, contracts, blocked):
    w = Watcher(pool, contracts)
    assert await settle(pool, w) == Checked(0, 0)  # still on hold
    await sql(FREE)
    assert await settle(pool, w, 9) == Checked(0, 0)
    await time_passes(pool, 1)
    assert (await w.check())[C] == Checked(1, 0) and await states(pool) == ["reopened"]
    assert (await w.check())[C] == Checked(0, 0)  # only once
    assert await refunds(pool) == []  # reopening never writes


async def test_a_hold_that_returns_starts_the_wait_again(pool, contracts, blocked):
    w = Watcher(pool, contracts)
    await sql(FREE)
    await settle(pool, w, 6)
    await sql(HOLD)
    await settle(pool, w, 6)
    await sql(FREE)
    assert (await settle(pool, w, 6)).reopened == 0


async def test_one_of_two_reasons_is_not_enough(pool, contracts):
    await sql("update shop.orders set hold = true, remaining_minor = 100")
    g = Gate(pool, contracts, "a")
    assert (await ask(g)).failing == ["HOLD", "LIMIT"]
    await sql(FREE)
    assert (await settle(pool, Watcher(pool, contracts))).reopened == 0


@pytest.mark.parametrize(
    "bad, good, code",
    [
        ("remaining_minor = 100", "remaining_minor = 10000", "LIMIT"),  # refused at the write
        ("hold = true", "hold = false", "STALE"),  # guarded, so the write gets a new question
    ],
)
async def test_a_refused_write_is_watched_too(pool, contracts, bad, good, code):
    g = Gate(pool, contracts, "a")
    q = await ask(g)
    await sql(f"update shop.orders set {bad}")
    o = await g.commit(C, q.question_id)
    assert o.code == code and len(o.failing) == 1
    await sql(f"update shop.orders set {good}")
    assert (await settle(pool, Watcher(pool, contracts))).reopened == 1


async def test_a_second_request_during_the_hold_comes_back(pool, contracts):
    g, w = Gate(pool, contracts, "a"), Watcher(pool, contracts)
    first = await refund(g, 2000)
    await sql(HOLD)
    second = (await ask(g, 2000)).question_id
    assert (await g.commit(C, second)).code == "POSSIBLE_DUPLICATE"
    assert (await g.commit(C, second, first.operation_id)).code == "HOLD"
    assert await states(pool) == ["written", "blocked"]
    await sql(FREE)
    assert (await settle(pool, w)).reopened == 1


async def test_a_withdrawn_or_overtaken_question_stays_closed(pool, contracts, blocked):
    q = await ask(blocked, 100)
    await blocked.close(C, q.question_id, "customer_withdrew")
    await sql(FREE)
    assert (await refund(Gate(pool, contracts, "b"), 50)).status == "COMMITTED"
    assert (await settle(pool, Watcher(pool, contracts))).reopened == 0
    assert await states(pool) == ["superseded", "withdrawn", "written"]


async def test_asking_twice_reopens_once(pool, contracts, blocked):
    await ask(blocked)
    await sql(FREE)
    assert (await settle(pool, Watcher(pool, contracts))).reopened == 1


async def test_a_new_watcher_waits_the_full_time(pool, contracts, blocked):
    await sql(FREE)
    await Watcher(pool, contracts).check()
    await time_passes(pool, 600)  # nobody looked in between
    assert (await Watcher(pool, contracts).check())[C].reopened == 0


async def test_a_deleted_record_never_reopens(pool, contracts, blocked):
    await sql("delete from shop.orders")
    assert (await settle(pool, Watcher(pool, contracts))).reopened == 0


@pytest.mark.parametrize(
    "change, reopened",
    [
        ({"require": [RAW["require"][1]]}, 1),  # the hold no longer matters
        (
            {
                "args": {"amount_minor": {"type": "integer", "maximum": 5000}},
                "require": [RAW["require"][1]],
            },
            0,
        ),
        (
            {
                "args": {"amount_minor": {"type": "string"}},
                "require": [],
                "effect": [],
                "record": {
                    "table": "shop.refunds",
                    "values": {"order_id": "$key", "operation_id": "amount_minor"},
                },
            },
            0,
        ),
    ],
)
async def test_the_rules_of_today_decide(pool, contracts, blocked, change, reopened):
    contract = parse_contract({**RAW, **change})
    assert (await settle(pool, Watcher(pool, {C: contract}))).reopened == reopened


async def test_a_value_that_its_column_no_longer_knows_stays_closed(pool):
    # A failing cast would stop the watch for every question under this contract.
    await sql("create type shop.mood as enum ('good', 'bad', 'awful')")
    await sql("create table shop.a (id text primary key, mood shop.mood, n int)")
    await sql("insert into shop.a values ('x', 'good', 1)")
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
    g, w = Gate(pool, {"t": c}, "a"), Watcher(pool, {"t": c})
    await g.ask("t", "x", {"mood": "awful"})
    await g.ask("t", "x", {"mood": "bad"})
    await sql("alter type shop.mood rename value 'awful' to 'poor'")
    await sql("update shop.a set mood = 'bad'")
    await w.check()
    await time_passes(pool, 11)
    assert (await w.check())["t"] == Checked(1, 0)
    assert await states(pool) == ["blocked", "reopened"]


async def test_a_question_in_use_is_left_for_the_next_check(pool, contracts, blocked):
    w = Watcher(pool, contracts)
    await sql(FREE)
    async with locked_by_another_system("select * from epoch.questions for update"):
        assert (await asyncio.wait_for(w.check(), 5))[C].reopened == 0
    assert (await settle(pool, w)).reopened == 1


async def test_one_broken_contract_does_not_stop_the_others(pool, contracts, blocked):
    broken = parse_contract(
        {**RAW, "name": "broken", "target": {"table": "shop.gone", "key": "order_id"}}
    )
    w = Watcher(pool, {"broken": broken, **contracts})
    await sql(FREE)
    assert (await settle(pool, w)).reopened == 1
    assert "broken" not in await w.check()


async def test_only_refusals_are_deleted(pool, contracts):
    g, w = Gate(pool, contracts, "a"), Watcher(pool, contracts)
    await refund(g, 100)
    await sql(HOLD)
    refused = (await ask(g)).question_id
    await g.commit(C, refused)
    await time_passes(pool, 29 * 24 * 60)
    assert (await w.check())[C].deleted == 0
    await time_passes(pool, 2 * 24 * 60)
    assert (await w.check())[C].deleted == 1
    assert await states(pool) == ["written"]
    assert await pool.fetchval("select count(*) from epoch.operations") == 1
    assert (await g.commit(C, refused)).code == "UNKNOWN_QUESTION"


async def test_a_contract_with_caps_is_not_watched(pool, contracts):
    await sql(HOLD)
    await ask(Gate(pool, contracts, "a"), 100, "refund_capped")
    await sql(FREE)
    w = Watcher(pool, contracts)
    await settle(pool, w)
    assert (await w.check())["refund_capped"].reopened == 0
    assert await states(pool) == ["blocked"]


async def test_a_silent_network_does_not_stop_the_watch(pool, contracts):
    async with SilentNetwork() as network:
        relayed = await create_pool(network.dsn)
        try:
            w = Watcher(relayed, contracts, deadline_s=1)
            assert C in await w.check()
            network.silent = True
            assert (await answered(w.check())).result() == {}
        finally:
            relayed.terminate()


async def test_a_write_during_the_deletion_is_kept(pool, contracts, dsn, watch_role):
    g = Gate(pool, contracts, "a")
    q = (await ask(g)).question_id
    await time_passes(pool, 31 * 24 * 60)
    # The watch has read this old question, but waits here before it locks it.
    await sql(
        f"{WATCH_GRANTS.format(role=watch_role)};"
        "create function epoch.pause() returns boolean language plpgsql as $$ begin "
        "if current_query() like '%for update of q%' then "
        "perform pg_advisory_xact_lock_shared(7); end if; return true; end $$;"
        "alter table epoch.questions enable row level security;"
        f"create policy pause on epoch.questions to {watch_role} using (epoch.pause())"
    )
    async with own_pool(dsn, watch_role) as own:
        async with locked_by_another_system("select pg_advisory_xact_lock(7)"):
            check = asyncio.create_task(Watcher(own, contracts).check())
            waits = (
                "select exists (select from pg_locks where locktype = 'advisory' and not granted)"
            )
            while not await pool.fetchval(waits):
                assert not check.done()
                await asyncio.sleep(0.01)
            assert (await g.commit(C, q)).status == "COMMITTED"
        assert (await check)[C] == Checked(0, 0)
    assert await states(pool) == ["written"]
    assert (await g.commit(C, q)).replayed
    assert await refunds(pool) == [7000]


async def test_the_watch_needs_to_delete(pool, contracts, watch_role):
    await sql(
        f"grant usage on schema shop, epoch to {watch_role};"
        f"grant select, insert, update on all tables in schema shop, epoch to {watch_role}"
    )
    async with pool.acquire() as c, c.transaction():
        await c.execute(f"set local role {watch_role}")
        assert await check_contract(c, contracts[C]) == []
        assert await check_contract(c, contracts[C], watch=True) == [
            "no DELETE privilege on epoch.questions",
            "no DELETE privilege on epoch.operations",
        ]


async def test_the_watch_only_reads_the_applications_tables(
    pool, contracts, dsn, blocked, watch_role
):
    await sql(WATCH_GRANTS.format(role=watch_role))
    async with own_pool(dsn, watch_role) as own:
        async with own.acquire() as conn:
            assert await check_contract(conn, contracts[C], watch=True) == []
        await sql(FREE)
        assert await settle(pool, Watcher(own, contracts)) == Checked(1, 0)
        await time_passes(pool, 31 * 24 * 60)
        assert (await Watcher(own, contracts).check())[C] == Checked(0, 1)


@pytest.mark.skipif(sys.platform == "win32", reason="no way to send Ctrl+C to one process")
@pytest.mark.skipif(signal.getsignal(signal.SIGINT) == signal.SIG_IGN, reason="Ctrl+C is off here")
async def test_ctrl_c_ends_the_watch_quietly(pool, dsn):
    watch = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "epoch_gate", "watch", "--contracts", str(SHOP / "contracts")),
        env={**os.environ, "EPOCH_DSN": dsn},
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await asyncio.sleep(2)
        watch.send_signal(signal.SIGINT)
        _, stderr = await asyncio.wait_for(watch.communicate(), 10)
    finally:
        if watch.returncode is None:
            watch.kill()
            await watch.wait()
    assert (watch.returncode, stderr) == (0, b"")


@pytest.mark.parametrize("every", ["0", "-1", "nan", "soon"])
def test_a_bad_interval_is_refused(every):
    with pytest.raises(SystemExit) as stopped:
        main(["watch", "--contracts", "x", "--every", every])
    assert stopped.value.code == 2


async def test_watch_reopens_while_it_runs(pool, contracts, dsn, tmp_path):
    text = (SHOP / "contracts" / "refund_reserve.yaml").read_text(encoding="utf-8")
    assert "settle_minutes: 10" in text
    (tmp_path / "c.yaml").write_text(text.replace("settle_minutes: 10", "settle_minutes: 0"))
    await sql("update shop.orders set hold = true")
    await ask(Gate(pool, contracts, "a"))
    watch = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "epoch_gate", "watch"),
        *("--contracts", str(tmp_path), "--every", "0.2"),
        env={**os.environ, "EPOCH_DSN": dsn},
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await sql("update shop.orders set hold = false")
        line = await asyncio.wait_for(watch.stderr.readline(), 20)
        assert line.decode().strip() == "refund_reserve: 1 reopened, 0 deleted"
        assert await states(pool) == ["reopened"]
    finally:
        watch.kill()
        await watch.wait()
