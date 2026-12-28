import asyncio

import pytest
from conftest import SHOP
from helpers import race, refund, refunds, sql, uncommitted

from epoch_gate.catalog import check_contract
from epoch_gate.contract import load_contracts
from epoch_gate.gate import Gate

OUTSIDE_REFUND = "insert into shop.refunds (order_id, amount_minor) values ('ord-7', 8000)"


async def test_parallel_refunds_stay_under_the_cap(pool, contracts):
    out = await race(pool, contracts, writers=16, amount=3000, contract="refund_capped")
    assert sum(o.status == "COMMITTED" for o in out) == 3 and sum(await refunds(pool)) == 9000
    assert {o.code for o in out if o.status != "COMMITTED"} == {"CAP"}


async def test_insert_by_another_system_is_counted(pool, contracts):
    g = Gate(pool, contracts, "a")
    async with uncommitted(OUTSIDE_REFUND) as other:
        task = asyncio.create_task(refund(g, 3000, contract="refund_capped"))
        await asyncio.sleep(0.3)
        assert not task.done()  # waiting for the other system to finish
        await other.commit()
    assert (await task).code == "CAP"
    assert await refunds(pool) == [8000]


async def test_example_cap_matches_the_database(pool, contracts):
    async with pool.acquire() as c:
        assert await check_contract(c, contracts["refund_capped"]) == []


@pytest.mark.parametrize(
    "change",
    [
        "alter table shop.refunds drop constraint refunds_order_id_fkey",
        # A deferred key is only checked at commit, so it holds nothing back until then.
        "alter table shop.refunds alter constraint refunds_order_id_fkey "
        "deferrable initially deferred",
    ],
)
async def test_cap_without_a_locking_foreign_key_is_refused(pool, contracts, change):
    await sql(change)
    async with pool.acquire() as c:
        assert (
            "cap CAP needs a foreign key, not deferrable, from shop.refunds.order_id "
            "to shop.orders.order_id"
        ) in await check_contract(c, contracts["refund_capped"])


@pytest.mark.parametrize("backwards", [False, True])
async def test_the_quickstart_contracts_never_refund_more_than_the_order(pool, backwards):
    served = load_contracts(SHOP / "contracts")  # what the README tells a new user to serve
    gate = Gate(pool, served, "a")
    for name in sorted(served, reverse=backwards):
        await refund(gate, 10000, contract=name)
    assert sum(await refunds(pool)) <= 10000


async def test_a_cap_on_rows_the_role_cannot_all_see_is_refused(pool, contracts):
    role = "epoch_test_partial"
    await sql(f"drop role if exists {role}")
    await sql(f"create role {role}")
    try:
        await sql(
            f"grant usage on schema shop, epoch to {role};"
            f"grant select, update on shop.orders to {role};"
            f"grant select, insert on shop.refunds to {role};"
            f"grant select, insert, update on epoch.questions, epoch.operations to {role};"
            "alter table shop.refunds enable row level security;"
            f"create policy own on shop.refunds to {role} "
            "using (operation_id is not null) with check (true)"
        )
        async with pool.acquire() as c, c.transaction():
            await c.execute(f"set local role {role}")
            problems = await check_contract(c, contracts["refund_capped"])
        assert problems == [
            "cap CAP cannot be trusted: row-level security on shop.refunds "
            "can hide rows from this role"
        ]
    finally:
        await sql(f"drop owned by {role}")
        await sql(f"drop role {role}")


async def test_cap_with_a_foreign_key_that_is_not_enforced_is_refused(pool, contracts):
    if int(await pool.fetchval("show server_version_num")) < 180000:
        pytest.skip("NOT ENFORCED foreign keys exist from PostgreSQL 18")
    await sql(
        "alter table shop.refunds drop constraint refunds_order_id_fkey;"
        "alter table shop.refunds add foreign key (order_id) references shop.orders not enforced"
    )
    async with pool.acquire() as c:
        assert (
            "cap CAP needs a foreign key, not deferrable, from shop.refunds.order_id "
            "to shop.orders.order_id"
        ) in await check_contract(c, contracts["refund_capped"])
