"""What becomes of a question: closing, states and the report."""

import asyncio
import os
import sys

import pytest
from conftest import SHOP
from helpers import ask, locked_by_another_system, refund, refunds, sql, states, time_passes
from mcp import Client

from epoch_gate.__main__ import main
from epoch_gate.gate import Gate
from epoch_gate.report import as_text, build_report
from epoch_gate.server import build_server

C = "refund_reserve"
HOLD = "update shop.orders set hold = true"


async def test_silence_after_a_yes_is_unexplained(pool, contracts):
    q = await ask(Gate(pool, contracts, "a"))
    assert await states(pool) == ["open"]
    await time_passes(pool, 31)
    assert await states(pool) == ["unexplained"]
    async with pool.acquire() as conn:
        report = await build_report(conn, contracts[C])
    assert report.counts == {"unexplained": 1}
    [line] = report.listed["unexplained"]
    assert (line.question_id, line.key, line.args) == (
        q.question_id,
        "ord-7",
        {"amount_minor": 7000},
    )


async def test_a_late_write_still_counts(pool, contracts):
    g = Gate(pool, contracts, "a")
    q = await ask(g)
    await time_passes(pool, 31)
    assert (await g.commit(C, q.question_id)).status == "COMMITTED"
    assert await states(pool) == ["written"]


@pytest.mark.parametrize(
    "held, reason, state",
    [
        (False, "customer_withdrew", "withdrawn"),
        (False, "other", "declined"),
        (False, "blocked", "unexplained"),  # nothing blocked it, so a person should look
        (True, "blocked", "blocked"),
        (True, "other", "blocked"),
        (True, "customer_withdrew", "withdrawn"),
    ],
)
async def test_closing_names_the_state(pool, contracts, held, reason, state):
    if held:
        await sql(HOLD)
    g = Gate(pool, contracts, "a")
    q = await ask(g)
    o = await g.close(C, q.question_id, reason)
    assert (o.status, o.code) == ("CLOSED", "NOTED")
    assert await states(pool) == [state]


async def test_closing_a_foreign_or_paid_question_changes_nothing(pool, contracts):
    g = Gate(pool, contracts, "a")
    q = await ask(g)
    assert (
        await Gate(pool, contracts, "b").close(C, q.question_id, "other")
    ).code == "UNKNOWN_QUESTION"
    assert (await g.close(C, q.question_id, "nope")).code == "INVALID_ARGS"
    await g.commit(C, q.question_id)
    assert (await g.close(C, q.question_id, "other")).code == "QUESTION_USED"
    assert await states(pool) == ["written"]


async def test_the_newest_question_stands_for_the_request(pool, contracts):
    g = Gate(pool, contracts, "a")
    await ask(g)
    await ask(g)
    await ask(g, 100)
    await time_passes(pool, 31)
    assert await states(pool) == ["superseded", "unexplained", "unexplained"]
    await refund(Gate(pool, contracts, "b"), 50)  # any amount, any agent
    assert await states(pool) == ["superseded"] * 3 + ["written"]


async def test_a_write_that_waited_for_its_row_overtakes_a_question_asked_meanwhile(
    pool, contracts
):
    g = Gate(pool, contracts, "a")
    q = await ask(g, 100)
    async with locked_by_another_system():
        write = asyncio.create_task(g.commit(C, q.question_id))
        await asyncio.sleep(0.2)  # its transaction has started and waits
        await ask(Gate(pool, contracts, "b"), 100)
    assert (await write).status == "COMMITTED"
    assert await states(pool) == ["written", "superseded"]


async def test_closing_during_the_write_does_not_deny_it(pool, contracts):
    g = Gate(pool, contracts, "a")
    q = await ask(g, 100)
    async with locked_by_another_system():
        write = asyncio.create_task(g.commit(C, q.question_id))
        await asyncio.sleep(0.2)
        close = asyncio.create_task(g.close(C, q.question_id, "other"))
        await asyncio.sleep(0.2)
    assert (await write).status == "COMMITTED" and await refunds(pool) == [100]
    assert (await close).code == "QUESTION_USED"


async def test_closing_a_question_in_use_can_be_retried(pool, contracts):
    g = Gate(pool, contracts, "a", lock_timeout_ms=200)
    q = (await ask(g)).question_id
    async with locked_by_another_system("select * from epoch.questions for update"):
        assert (await g.close(C, q, "other")).code == "BUSY"
    assert (await g.close(C, q, "other")).code == "NOTED"


@pytest.mark.parametrize("reason", ["blocked", "customer_withdrew", "other"])
async def test_a_closed_question_writes_nothing(pool, contracts, reason):
    g = Gate(pool, contracts, "a")
    q = (await ask(g)).question_id
    await g.close(C, q, reason)
    await sql("update shop.orders set status = 'returned'")  # no way around it by a new question
    before = await states(pool)
    o = await g.commit(C, q)
    assert (o.status, o.code, o.question_id) == ("CONFLICT", "QUESTION_CLOSED", None)
    assert await refunds(pool) == []
    assert await states(pool) == before
    assert (await refund(g, 7000)).status == "COMMITTED"  # asking again is the way


async def test_closing_an_older_question_closes_the_newest(pool, contracts):
    g = Gate(pool, contracts, "a")
    old = (await ask(g, 100)).question_id
    await sql("update shop.orders set status = 'returned'")
    assert (await g.commit(C, old)).code == "STALE"
    assert (await g.close(C, old, "customer_withdrew")).code == "NOTED"
    assert await states(pool) == ["withdrawn"]


async def test_a_duplicate_that_the_agent_drops_needs_no_explanation(pool, contracts):
    g = Gate(pool, contracts, "a")
    await refund(g, 100)  # the reply is lost, so the agent asks again
    assert (await refund(g, 100)).code == "POSSIBLE_DUPLICATE"
    await time_passes(pool, 31)
    assert await states(pool) == ["written", "superseded"]


async def test_report_lists_what_a_person_should_see(pool, contracts, dsn, monkeypatch, capsys):
    g = Gate(pool, contracts, "support-bot")
    q = await ask(g, 7000)
    await sql("update shop.orders set hold = true")
    await ask(g, 100)
    await time_passes(pool, 31)
    monkeypatch.setenv("EPOCH_DSN", dsn)
    args = ["report", "--contracts", str(SHOP / "contracts")]
    assert await asyncio.to_thread(main, args) == 0
    out = capsys.readouterr().out
    assert "refund_reserve: 2 cases" in out
    assert "1  allowed, but nothing was written" in out
    assert "1  blocked, retested by `watch`" in out
    assert f'ord-7  {{"amount_minor": 7000}}  support-bot  {q.question_id}' in out


async def test_the_report_survives_an_old_code_page(pool, contracts, dsn):
    await pool.execute("update shop.orders set order_id = 'заказ-7'")
    await ask(Gate(pool, contracts, "a"), key="заказ-7")
    await time_passes(pool, 31)
    report = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "epoch_gate", "report", "--contracts", str(SHOP / "contracts")),
        env={**os.environ, "EPOCH_DSN": dsn, "PYTHONIOENCODING": "cp1252"},  # Windows, to a file
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(report.communicate(), 20)
    assert (report.returncode, err) == (0, b"")
    assert "заказ-7".encode("ascii", "backslashreplace") in out


async def test_a_long_list_is_cut_and_caps_promise_no_watch(pool, contracts):
    await pool.execute(
        "insert into shop.orders (order_id, total_minor, remaining_minor, currency, status) "
        "select 'o-' || i, 100, 100, 'USD', 'delivered' from generate_series(1, 51) as i"
    )
    g = Gate(pool, contracts, "a")
    for i in range(1, 52):
        await ask(g, 1, key=f"o-{i}")
        await time_passes(pool, 1)
    await time_passes(pool, 31)
    await ask(g, 10001, "refund_capped")
    async with pool.acquire() as conn:
        reports = [await build_report(conn, contracts[name]) for name in (C, "refund_capped")]
    assert [line.key for line in reports[0].listed["unexplained"]] == [
        f"o-{i}" for i in range(1, 51)
    ]
    text = as_text(reports)
    assert "    and 1 more\n" in text
    assert "refund_capped: 1 case\n" in text and "1  blocked\n" in text


async def test_the_close_tool(pool, contracts):
    server = build_server(Gate(pool, contracts, "a"), dict.fromkeys(contracts, "string"))
    async with Client(server) as c:
        tools = {t.name: t.input_schema for t in (await c.list_tools()).tools}
        reasons = tools["refund_reserve_close"]["properties"]["reason"]["enum"]
        assert reasons == ["blocked", "customer_withdrew", "other"]
        q = await c.call_tool("refund_reserve_ask", {"order_id": "ord-7", "amount_minor": 1})
        question = q.structured_content["question_id"]
        for bad in ({"question_id": question}, {"question_id": question, "reason": "bored"}):
            r = await c.call_tool("refund_reserve_close", bad)
            assert r.structured_content["code"] == "INVALID_ARGS"
        r = await c.call_tool("refund_reserve_close", {"question_id": question, "reason": "other"})
    assert r.is_error is False and r.structured_content["status"] == "CLOSED"
