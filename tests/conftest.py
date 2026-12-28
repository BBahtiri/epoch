import asyncio
import os
import secrets
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import helpers
import pytest
import yaml

from epoch_gate.contract import load_contracts, parse_contract
from epoch_gate.db import create_pool, install

SERVER_DSN = os.environ.get(
    "EPOCH_TEST_DSN", "postgresql://postgres:postgres@localhost:55432/postgres"
)
SHOP = Path(__file__).parent.parent / "examples" / "shop"
RAW = yaml.safe_load((SHOP / "contracts" / "refund_reserve.yaml").read_text(encoding="utf-8"))


async def _on_server(statement: str) -> None:
    conn = await asyncpg.connect(SERVER_DSN)
    try:
        await conn.execute(statement)
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def dsn():
    """A database of our own, so that tests never touch existing schemas."""
    name = f"epoch_test_{secrets.token_hex(4)}"
    asyncio.run(_on_server(f"create database {name}"))
    helpers.DSN = urlsplit(SERVER_DSN)._replace(path=f"/{name}").geturl()
    yield helpers.DSN
    asyncio.run(_on_server(f"drop database {name} with (force)"))


async def _fresh_shop() -> None:
    await helpers.sql("drop schema if exists shop cascade")
    await helpers.sql("drop schema if exists epoch cascade")
    await helpers.sql((SHOP / "schema.sql").read_text(encoding="utf-8"))


@pytest.fixture
async def shop(dsn):
    """A fresh shop schema and no epoch schema."""
    await _fresh_shop()
    return dsn


@pytest.fixture
def shop_only_database(dsn, monkeypatch):
    """For the command line, which reads EPOCH_DSN and runs its own event loop."""
    asyncio.run(_fresh_shop())
    monkeypatch.setenv("EPOCH_DSN", dsn)


@pytest.fixture
async def pool(shop):
    pool = await create_pool(shop, max_size=25)
    async with pool.acquire() as conn:
        await install(conn)
    yield pool
    await pool.close()


@pytest.fixture(scope="session")
def contracts():
    return {**load_contracts(SHOP / "contracts"), **load_contracts(SHOP / "capped")}


@pytest.fixture
def typed():
    """refund_reserve that also shows and guards a decimal and a timestamp."""
    extra = ["rate", "updated_at"]
    contract = parse_contract({**RAW, "show": RAW["show"] + extra, "guard": RAW["guard"] + extra})
    return {contract.name: contract}
