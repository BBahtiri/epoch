import pytest
from conftest import RAW
from helpers import balance, race, refund, refunds, sql

from epoch_gate.contract import parse_contract
from epoch_gate.gate import Gate


async def _operations(pool):
    rows = await pool.fetch("select status, code from epoch.operations order by created_at")
    return [(row["status"], row["code"]) for row in rows]


async def test_commit_writes_change_record_and_outcome(pool, contracts):
    o = await refund(Gate(pool, contracts, "a"), 7000)
    assert (o.status, o.code, o.current["remaining_minor"]) == ("COMMITTED", "OK", 3000)
    assert o.message == "Done. Do not send this again."
    assert await balance(pool) == 3000 and await refunds(pool) == [7000]
    assert await pool.fetchval("select operation_id from shop.refunds") == o.operation_id
    assert await _operations(pool) == [("COMMITTED", "OK")]


async def test_twenty_writers_cannot_exceed_the_balance(pool, contracts):
    out = await race(pool, contracts, writers=20, amount=7000)
    assert (
        sorted((o.status, o.code) for o in out)
        == [("COMMITTED", "OK")] + [("REJECTED", "LIMIT")] * 19
    )
    assert await balance(pool) == 3000


async def test_valid_parallel_writes_do_not_block_each_other(pool, contracts):
    out = await race(pool, contracts, writers=20, amount=100)
    assert {o.status for o in out} == {"COMMITTED"} and await balance(pool) == 8000


@pytest.mark.parametrize("new", ["'returned'", "null"])
async def test_changed_fact_is_stale_and_carries_a_new_receipt(pool, contracts, new):
    g = Gate(pool, contracts, "a")
    r = await g.read("refund_reserve", "ord-7")
    await sql(f"update shop.orders set status = {new}")
    o = await refund(g, 100, r.receipt_id)
    assert (o.status, o.code) == ("CONFLICT", "STALE")
    assert o.changed["status"]["seen"] == "delivered" and set(o.changed) == {"status"}
    assert await refunds(pool) == []
    assert await _operations(pool) == [("CONFLICT", "STALE")]
    assert (await refund(g, 100, o.receipt_id)).status == "COMMITTED"


async def test_foreign_receipts_are_unknown(pool, contracts):
    r = await Gate(pool, contracts, "a").read("refund_reserve", "ord-7")
    o = await refund(Gate(pool, contracts, "b"), 100, r.receipt_id)
    assert (o.status, o.code) == ("ERROR", "UNKNOWN_RECEIPT")
    assert o == await refund(Gate(pool, contracts, "b"), 100, "rcpt_made_up")
    assert o == await refund(Gate(pool, contracts, "b"), 100, "rcpt_\x00")
    assert await refunds(pool) == []


@pytest.mark.parametrize("amount", [True, 0, "100"])
async def test_invalid_args_write_nothing(pool, contracts, amount):
    o = await refund(Gate(pool, contracts, "a"), amount)
    assert (o.status, o.code) == ("ERROR", "INVALID_ARGS")
    assert await refunds(pool) == [] and await _operations(pool) == []


async def test_receipt_from_another_contract_is_unknown(pool, contracts):
    other = parse_contract({**RAW, "name": "other"})
    g = Gate(pool, {**contracts, "other": other}, "a")
    r = await g.read("other", "ord-7")
    o = await refund(g, 100, r.receipt_id)
    assert (o.status, o.code) == ("ERROR", "UNKNOWN_RECEIPT")
    assert await refunds(pool) == []


async def test_deleted_order(pool, contracts):
    g = Gate(pool, contracts, "a")
    r = await g.read("refund_reserve", "ord-7")
    await sql("delete from shop.orders")
    o = await refund(g, 100, r.receipt_id)
    assert (o.status, o.code, o.receipt_id) == ("REJECTED", "NOT_FOUND", None)
    assert await refunds(pool) == []


@pytest.mark.parametrize(
    "change, code",
    [("hold = true", "HOLD"), ("remaining_minor = null", "LIMIT"), ("hold = false", "LIMIT")],
)
async def test_rules_are_checked_on_the_current_row(pool, contracts, change, code):
    await sql(f"update shop.orders set {change}")
    o = await refund(Gate(pool, contracts, "a"), 20000 if change == "hold = false" else 100)
    assert (o.status, o.code) == ("REJECTED", code)
    assert o.message == "A limit or rule blocks this action."
    assert await refunds(pool) == [] and await _operations(pool) == [("REJECTED", code)]


async def test_new_rules_need_a_new_look(pool, contracts):
    r = await Gate(pool, contracts, "a").read("refund_reserve", "ord-7")
    stricter = parse_contract({**RAW, "args": {"amount_minor": {"type": "integer", "minimum": 2}}})
    o = await refund(Gate(pool, {stricter.name: stricter}, "a"), 100, r.receipt_id)
    assert (o.status, o.code) == ("CONFLICT", "CONTRACT_CHANGED")
    assert o.receipt_id and await refunds(pool) == []


@pytest.mark.parametrize(
    "change", ["rate = 1.11", "updated_at = updated_at + interval '1 microsecond'"]
)
async def test_decimal_and_time_facts_are_guarded(pool, typed, change):
    g = Gate(pool, typed, "a")
    r = await g.read("refund_reserve", "ord-7")
    await sql(f"update shop.orders set {change}")
    o = await refund(g, 100, r.receipt_id)
    assert (o.status, o.code) == ("CONFLICT", "STALE")
    assert await refunds(pool) == []


@pytest.mark.parametrize(
    "refusal",
    [
        "alter table shop.refunds add check (amount_minor < 5000)",
        "create function shop.no() returns trigger language plpgsql as "
        "$$ begin raise exception 'closed'; end $$; "
        "create trigger no before insert on shop.refunds for each row execute function shop.no()",
        # A trigger that skips the row raises nothing, so only the row count shows it.
        "create function shop.skip() returns trigger language plpgsql as "
        "$$ begin return null; end $$; "
        "create trigger skip before insert on shop.refunds "
        "for each row execute function shop.skip()",
    ],
)
async def test_database_refusal(pool, contracts, refusal):
    await sql(refusal)
    o = await refund(Gate(pool, contracts, "a"), 7000)
    assert (o.status, o.code) == ("ERROR", "DB_REFUSED")
    assert await balance(pool) == 10000 and await refunds(pool) == []
    assert await _operations(pool) == []


async def test_a_refusal_names_every_failing_rule(pool, contracts):
    await sql("update shop.orders set hold = true, remaining_minor = 50")
    o = await refund(Gate(pool, contracts, "a"), 100)
    assert (o.status, o.code, o.failing) == ("REJECTED", "HOLD", ["HOLD", "LIMIT"])
