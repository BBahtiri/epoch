import asyncio

import pytest
from helpers import race, refund, refunds, sql, uncommitted

from epoch_gate.catalog import check_contract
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
