import json
import os
import sys

import pytest
from conftest import SHOP
from helpers import refunds, sql
from mcp import Client, StdioServerParameters
from mcp.shared.exceptions import MCPError

from epoch_gate.__main__ import main
from epoch_gate.gate import Gate
from epoch_gate.server import build_server

CONTRACTS = SHOP / "contracts"
KEY_TYPES = {"refund_reserve": "string", "refund_capped": "string"}


@pytest.fixture
def server(pool, contracts):
    return build_server(Gate(pool, contracts, "a"), KEY_TYPES)


@pytest.fixture
def stdio_params(dsn):
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "epoch_gate", "serve", "--contracts", str(CONTRACTS), "--principal", "a"],
        env={**os.environ, "EPOCH_DSN": dsn},
    )


async def test_tools_and_schemas(server):
    async with Client(server) as c:
        listed = (await c.list_tools()).tools
    tools = {t.name: t for t in listed}
    assert [t.name for t in listed] == sorted(tools)
    assert set(tools) == {
        "refund_reserve_read",
        "refund_reserve_commit",
        "refund_capped_read",
        "refund_capped_commit",
    }
    commit = tools["refund_reserve_commit"].input_schema
    assert commit["required"] == ["receipt_id", "amount_minor"]
    assert commit["additionalProperties"] is False
    assert commit["properties"]["amount_minor"] == {"type": "integer", "minimum": 1}
    read = tools["refund_reserve_read"].input_schema
    assert read["properties"] == {"order_id": {"type": "string"}}
    assert read["required"] == ["order_id"]
    assert tools["refund_reserve_read"].annotations.read_only_hint is True
    assert tools["refund_reserve_commit"].annotations.idempotent_hint is True


async def test_full_cycle_over_stdio(stdio_params, pool):
    async with Client(stdio_params) as c:
        r = await c.call_tool("refund_reserve_read", {"order_id": "ord-7"})
        args = {"receipt_id": r.structured_content["receipt_id"], "amount_minor": 7000}
        first = await c.call_tool("refund_reserve_commit", args)
        again = await c.call_tool("refund_reserve_commit", args)
    assert first.is_error is False and first.structured_content["status"] == "COMMITTED"
    assert again.structured_content["replayed"] is True and await refunds(pool) == [7000]


async def test_text_alone_carries_everything(server):
    # Not every client shows structured content to the model.
    async with Client(server) as c:
        read = await c.call_tool("refund_reserve_read", {"order_id": "ord-7"})
        assert json.loads(read.content[0].text) == read.structured_content
        await sql("update shop.orders set status = 'returned'")
        args = {"receipt_id": read.structured_content["receipt_id"], "amount_minor": 1}
        o = await c.call_tool("refund_reserve_commit", args)
    assert o.is_error is True
    assert o.content[0].text == o.structured_content["message"]
    assert json.loads(o.content[1].text) == o.structured_content


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"receipt_id": 5, "amount_minor": 1},
        {"receipt_id": "x", "amount_minor": 1, "extra": 1},
        {"receipt_id": "x", "amount_minor": 1, "distinct_from": 7},
    ],
)
async def test_bad_calls_are_errors_not_crashes(server, args):
    async with Client(server) as c:
        r = await c.call_tool("refund_reserve_commit", args)
    assert r.is_error is True and r.structured_content["code"] == "INVALID_ARGS"


@pytest.mark.parametrize("args", [{}, {"order_id": 5}, {"order_id": "ord-7", "extra": 1}])
async def test_bad_reads_are_errors(server, args):
    async with Client(server) as c:
        r = await c.call_tool("refund_reserve_read", args)
    assert r.is_error is True and r.structured_content["code"] == "INVALID_ARGS"


async def test_a_failed_read_says_so_without_details(server):
    await sql("alter table shop.orders drop column hold")
    async with Client(server) as c:
        r = await c.call_tool("refund_reserve_read", {"order_id": "ord-7"})
    assert r.is_error is True and r.structured_content["code"] == "READ_FAILED"
    assert "hold" not in r.content[0].text + r.content[1].text


async def test_unknown_tool(server):
    async with Client(server) as c:
        with pytest.raises(MCPError):
            await c.call_tool("refund_reserve_delete", {})


def test_init_then_check(shop_only_database, capsys):
    assert main(["check", "--contracts", str(CONTRACTS)]) == 1
    assert "run `epoch-gate init`" in capsys.readouterr().err
    assert main(["init"]) == 0
    assert main(["check", "--contracts", str(CONTRACTS)]) == 0


def test_serve_refuses_a_contract_that_does_not_fit(shop_only_database, tmp_path, capsys):
    text = (CONTRACTS / "refund_reserve.yaml").read_text(encoding="utf-8")
    (tmp_path / "broken.yaml").write_text(
        text.replace("currency, status, hold]   #", "currency, status, hold, nope]   #"),
        encoding="utf-8",
    )
    assert main(["init"]) == 0
    assert main(["serve", "--contracts", str(tmp_path), "--principal", "a"]) == 1
    assert "column shop.orders.nope does not exist" in capsys.readouterr().err


@pytest.mark.parametrize("command", [["init"], ["check", "--contracts", str(CONTRACTS)]])
def test_without_a_connection_string(monkeypatch, capsys, command):
    monkeypatch.delenv("EPOCH_DSN", raising=False)
    assert main(command) == 2
    assert "EPOCH_DSN" in capsys.readouterr().err


def test_an_unreachable_database_is_reported_without_a_traceback(monkeypatch, capsys):
    monkeypatch.setenv("EPOCH_DSN", "postgresql://postgres:secret@localhost:1/postgres")
    assert main(["init"]) == 1
    err = capsys.readouterr().err
    assert "database" in err and "secret" not in err


def test_check_warns_about_a_fact_that_nothing_checks(shop_only_database, tmp_path, capsys):
    text = (CONTRACTS / "refund_reserve.yaml").read_text(encoding="utf-8")
    loose = text.replace("guard: [currency, status, hold]", "guard: [currency, hold]")
    (tmp_path / "c.yaml").write_text(loose, encoding="utf-8")
    assert main(["init"]) == 0 and main(["check", "--contracts", str(tmp_path)]) == 0
    assert "warning: refund_reserve: nothing checks status" in capsys.readouterr().err
