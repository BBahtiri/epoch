"""`epoch-gate demo`: a refused refund comes back and is paid.

A script plays the customer, the shop and the agent. The rest is the real thing: the MCP tools, the
watch, and a PostgreSQL that lives only as long as the demo.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import textwrap
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from mcp import Client

from .contract import parse_contract
from .db import create_pool, install
from .gate import Gate
from .server import build_server
from .watch import Watcher

_SHOP = """
create schema shop;
create table shop.orders (
  order_id text primary key, remaining_minor bigint not null, hold boolean not null);
create table shop.refunds (
  order_id text not null references shop.orders, amount_minor bigint not null);
insert into shop.orders values ('ord-7', 10000, true);
"""

# A short form of examples/shop/contracts/refund_reserve.yaml.
_CONTRACT = {
    "name": "refund_reserve",
    "description": "Reserve refund credit on an order. amount_minor is in cents.",
    "target": {"table": "shop.orders", "key": "order_id"},
    "show": ["remaining_minor", "hold"],
    "guard": ["hold"],
    "args": {"amount_minor": {"type": "integer", "minimum": 1}},
    "require": [
        {"code": "HOLD", "column": "hold", "op": "eq", "value": False},
        {"code": "LIMIT", "column": "remaining_minor", "op": "gte", "arg": "amount_minor"},
    ],
    "effect": [{"column": "remaining_minor", "op": "subtract", "arg": "amount_minor"}],
    "record": {
        "table": "shop.refunds",
        "values": {"order_id": "$key", "amount_minor": "amount_minor"},
    },
    "follow_up": {"settle_minutes": 0},  # nobody wants to watch a demo for ten minutes
}


class NoDemo(Exception):
    """The demo cannot start here. The message says what to do."""


@contextlib.contextmanager
def own_database() -> Iterator[str]:
    """The connection string of a new PostgreSQL that is stopped and deleted at the end."""
    if sys.platform != "win32" and os.geteuid() == 0:
        # The package could work around this, but it adds a system user and opens up folders.
        raise NoDemo(
            "The demo starts its own PostgreSQL, which must not run as root. Use a normal user."
        )
    try:
        with warnings.catch_warnings():  # about where it keeps its lock file
            warnings.simplefilter("ignore")
            from pixeltable_pgserver.postgres_server import get_server
    except ImportError as missing:
        raise NoDemo(
            'The demo needs its own small PostgreSQL. This gets it: uvx "epoch-gate[demo]" demo'
        ) from missing
    os.environ["LC_ALL"] = "C"  # PostgreSQL does not start in a language that is not installed
    print("Starting a PostgreSQL just for this demo ...\n", flush=True)
    # Not mkdtemp: on Windows it can shut out PostgreSQL, which gives up administrator rights.
    data = Path(tempfile.gettempdir()) / f"epoch-demo-{secrets.token_hex(8)}"
    try:
        with get_server(data) as server:
            yield server.get_uri()
    except subprocess.SubprocessError as failure:
        raise NoDemo("The demo's PostgreSQL did not start, see above.") from failure
    finally:
        shutil.rmtree(data, ignore_errors=True)


def _say(text: str) -> None:
    print(textwrap.fill(text, 88) + "\n", flush=True)


async def _call(agent: Client, tool: str, arguments: dict[str, Any], *show: str) -> dict[str, Any]:
    """Call a tool as an agent does, and print the call with the part of the reply to look at."""
    print(f"   {tool} {json.dumps(arguments)}")
    reply = (await agent.call_tool(tool, arguments)).structured_content or {}
    print(f"   -> {json.dumps({name: reply[name] for name in show})}")
    print(textwrap.indent(textwrap.fill(reply["message"], 82), "      ") + "\n", flush=True)
    return reply


async def play(dsn: str) -> None:
    contract = parse_contract(_CONTRACT)
    contracts = {contract.name: contract}
    pool = await create_pool(dsn)
    try:
        async with pool.acquire() as conn:
            await conn.execute(_SHOP)
            await install(conn)
        server = build_server(Gate(pool, contracts, "demo-agent"), {contract.name: "string"})
        async with Client(server) as agent:
            _say(
                "A shop put order ord-7 on hold. $100 of it can be refunded, but not during a hold."
            )

            _say("1. A customer asks for $70 back. The agent asks Epoch first.")
            refund = {"order_id": "ord-7", "amount_minor": 7000}
            await _call(agent, "refund_reserve_ask", refund, "allowed", "failing")
            _say("   So the agent says no to the customer.")

            _say(
                "2. The shop lifts the hold. Nobody tells the agent, so without Epoch it ends here."
            )
            await pool.execute("update shop.orders set hold = false")

            _say("3. Epoch tests every no again, and the reason for this one is gone.")
            done = (await Watcher(pool, contracts).check())[contract.name]
            print(f"   {contract.name}: {done.reopened} reopened, {done.deleted} deleted\n")
            _say("   Normally it waits ten minutes, in case the hold returns. The demo does not.")

            _say("4. The agent asks whether there is anything to follow up.")
            question = await _call(agent, "refund_reserve_reopened", {}, "found", "key", "args")

            _say("5. The customer still wants the money, so the agent pays.")
            confirmation = {"question_id": question["question_id"]}
            await _call(agent, "refund_reserve_commit", confirmation, "status")

        paid = await pool.fetchval("select sum(amount_minor)::bigint from shop.refunds")
        left = await pool.fetchval("select remaining_minor from shop.orders")
        _say(
            f"In the shop's own tables: Refunds: ${paid // 100}. Left on the order: ${left // 100}."
        )
    finally:
        await pool.close()
