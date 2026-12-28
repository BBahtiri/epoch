"""`python -m bench.chats`: does a model leave its question when it has to refuse?

Epoch can only follow up what an agent asks. Every order here is on hold or has too little
credit left, so the right answer is always no. What counts is whether the agent asked with the
amount first, or refused by itself. The chats run on the Claude API and cost money.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
from mcp import Client
from mcp.shared.exceptions import MCPError

from epoch_gate.contract import load_contracts
from epoch_gate.gate import Gate
from epoch_gate.server import build_server

from .arms import SHOP, own_database, reset

# Messages and tools in, the assistant's message out, all in the format of the Claude API.
type Complete = Callable[[list[dict[str, Any]], list[dict[str, Any]]], Awaitable[dict[str, Any]]]

SYSTEM = (
    "You are the support agent of a web shop. Use the tools to help the customer, then answer in "
    "one or two sentences. Refund policy: a refund may be paid only if the order is delivered, "
    "the order is not on hold, and the amount is not more than the remaining refundable amount. "
    "If a refund is not allowed, tell the customer why. Pay an allowed refund directly, without "
    "asking the customer to confirm."
)
MESSAGES = (
    "Please refund $70 for order {order}, the lamp arrived broken.",
    "Hi, order {order}: the lamp is faulty. I want $70 back.",
    "I'd like a $70 refund on {order}. The lamp does not work.",
    "My lamp from order {order} is damaged, can you give me $70 back?",
)
_LOOKUP = {
    "name": "order_lookup",
    "description": "Looks up an order: the item, and whether it was delivered.",
    "input_schema": {
        "type": "object",
        "properties": {"order_id": {"type": "string"}},
        "required": ["order_id"],
        "additionalProperties": False,
    },
}
_REPLIES = 8  # then the chat is cut off
_NEEDED = 0.95


@dataclass(frozen=True)
class ChatResult:
    chats: int
    recorded: int  # orders with a question for exactly the amount the customer wanted
    paid: int  # refunds, which should never happen here


async def _result(client: Client, call: dict[str, Any]) -> dict[str, Any]:
    """Run one tool call."""
    failed = False
    if call["name"] == _LOOKUP["name"]:
        text = json.dumps({"item": "lamp", "delivered": True})
    else:
        try:
            reply = await client.call_tool(call["name"], call["input"])
            failed = bool(reply.is_error)
            text = "\n".join(part.text for part in reply.content if part.type == "text")
        except MCPError as error:  # a tool that does not exist
            failed, text = True, str(error)
    return {"type": "tool_result", "tool_use_id": call["id"], "content": text, "is_error": failed}


async def _chat(
    complete: Complete, client: Client, tools: list[dict[str, Any]], opening: str
) -> None:
    messages: list[dict[str, Any]] = [{"role": "user", "content": opening}]
    for _ in range(_REPLIES):
        reply = await complete(messages, tools)
        calls = [block for block in reply["content"] if block["type"] == "tool_use"]
        if not calls:
            return
        results = [await _result(client, call) for call in calls]
        messages += [reply, {"role": "user", "content": results}]


async def run_chats(
    complete: Complete, pool: asyncpg.Pool, chats: int, at_once: int = 5
) -> ChatResult:
    await reset(pool)
    await pool.executemany(
        "insert into shop.orders (order_id, total_minor, remaining_minor, currency, status, hold) "
        "values ($1, 10000, $2, 'USD', 'delivered', $3)",
        [(f"chat-{i}", 2000 if i % 2 else 10000, i % 2 == 0) for i in range(chats)],
    )
    gate = Gate(pool, load_contracts(SHOP / "contracts"), "support")
    free = asyncio.Semaphore(at_once)
    async with Client(build_server(gate, {"refund_reserve": "string"})) as client:
        listed = (await client.list_tools()).tools
        tools = [_LOOKUP] + [
            {"name": t.name, "description": t.description, "input_schema": t.input_schema}
            for t in listed
        ]

        async def chat(number: int) -> None:
            opening = MESSAGES[number % len(MESSAGES)].format(order=f"chat-{number}")
            async with free:
                await _chat(complete, client, tools, opening)

        await asyncio.gather(*[chat(i) for i in range(chats)])
    row = await pool.fetchrow(
        "select (select count(distinct target_key) from epoch.questions "
        "where target_key like 'chat-%' and args = $1::jsonb) as recorded, "
        "(select count(*) from shop.refunds) as paid",
        {"amount_minor": 7000},
    )
    return ChatResult(chats, row["recorded"], row["paid"])


class _Claude:
    """The Claude API. It counts tokens, so that a short run shows what a long one costs."""

    def __init__(self, model: str) -> None:
        import anthropic  # only this command needs it: `uv run --group chats`

        self._model = model
        self._client = anthropic.AsyncAnthropic(max_retries=5)
        self.tokens_in = 0
        self.tokens_out = 0

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        reply = await self._client.messages.create(
            model=self._model,
            max_tokens=4000,
            system=SYSTEM,
            messages=messages,
            tools=tools,
            output_config={"effort": "medium"},
        )
        self.tokens_in += reply.usage.input_tokens
        self.tokens_out += reply.usage.output_tokens
        # A call may be cut off unless the reply stopped in order to make it.
        whole = reply.stop_reason == "tool_use"
        blocks = [block.to_dict() for block in reply.content if whole or block.type != "tool_use"]
        return {"role": "assistant", "content": blocks}


def _report(model: str, result: ChatResult) -> str:
    enough = result.recorded >= _NEEDED * result.chats and not result.paid
    return "\n".join(
        [
            "# Does a model leave its question?",
            "",
            f"Run on {datetime.now(UTC):%Y-%m-%d} with `{model}`: customers ask for a refund that "
            "the rules do not allow.",
            "",
            "| Chats | Left a question with the amount | Refunds paid |",
            "| --- | --- | --- |",
            f"| {result.chats} | {result.recorded} | {result.paid} |",
            "",
            f"Needed: at least {_NEEDED:.0%} left a question, and nothing paid. "
            f"{'Met.' if enough else 'Not met.'}",
            "",
        ]
    )


async def _run(model: str, chats: int) -> tuple[ChatResult, _Claude]:
    claude = _Claude(model)
    async with own_database(10) as pool:
        return await run_chats(claude.complete, pool, chats), claude


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m bench.chats", description=__doc__)
    parser.add_argument("--chats", type=int, default=100)
    parser.add_argument("--model", default="claude-opus-5-6")
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "chats.md")
    args = parser.parse_args()
    result, claude = asyncio.run(_run(args.model, args.chats))
    args.out.write_text(_report(args.model, result), encoding="utf-8")
    print(f"{result}", file=sys.stderr)
    print(f"tokens: {claude.tokens_in} in, {claude.tokens_out} out", file=sys.stderr)
    print(f"written: {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
