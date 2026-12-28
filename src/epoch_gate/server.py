"""The MCP face of the gate: four tools per contract."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from mcp import types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError

from . import __version__
from .contract import BooleanArg, Contract, IntegerArg, InvalidArgs, StringArg
from .gate import Gate
from .outcome import CLOSE_REASONS, Outcome, error

_log = logging.getLogger("epoch_gate")


def _argument_schema(spec: IntegerArg | StringArg | BooleanArg) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": spec.type}
    if isinstance(spec, IntegerArg):
        if spec.minimum is not None:
            schema["minimum"] = spec.minimum
        if spec.maximum is not None:
            schema["maximum"] = spec.maximum
    if isinstance(spec, StringArg) and spec.max_length is not None:
        schema["maxLength"] = spec.max_length
    return schema


def _object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _tools(contract: Contract, key_type: str) -> list[types.Tool]:
    name, about = contract.name, contract.description
    questions = {
        contract.target.key: {"type": key_type},
        **{arg: _argument_schema(spec) for arg, spec in contract.args.items()},
    }
    ask = types.Tool(
        name=f"{name}_ask",
        description=f"{about} Asks whether this may be done now, and writes nothing. Returns "
        f"allowed or every failing rule, the current facts, and a question_id for {name}_commit.",
        input_schema=_object_schema(questions, list(questions)),
        annotations=types.ToolAnnotations(read_only_hint=True),
    )
    confirmation = {
        "question_id": {"type": "string", "description": f"From {name}_ask."},
        "distinct_from": {
            "type": "string",
            "description": "Only to confirm a POSSIBLE_DUPLICATE: its duplicate_of value.",
        },
    }
    commit = types.Tool(
        name=f"{name}_commit",
        description=f"{about} Does what was asked, if the facts and rules still hold. The "
        "arguments come from the question. Sending the identical call again never writes twice.",
        input_schema=_object_schema(confirmation, ["question_id"]),
        annotations=types.ToolAnnotations(read_only_hint=False, idempotent_hint=True),
    )
    close = types.Tool(
        name=f"{name}_close",
        description="Closes a question without writing, and says why. Use customer_withdrew if "
        "the customer no longer wants it.",
        input_schema=_object_schema(
            {
                "question_id": {"type": "string", "description": f"From {name}_ask."},
                "reason": {"type": "string", "enum": list(CLOSE_REASONS)},
            },
            ["question_id", "reason"],
        ),
        annotations=types.ToolAnnotations(read_only_hint=False, idempotent_hint=True),
    )
    reopened = types.Tool(
        name=f"{name}_reopened",
        description="Returns one earlier refusal whose reasons have gone, with current facts and "
        "a question_id, or found: false. Check with the customer before you commit.",
        input_schema=_object_schema({}, []),
        annotations=types.ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    )
    return [ask, commit, close, reopened]


def _result(payload: dict[str, Any], *, is_error: bool) -> types.CallToolResult:
    # The message comes first, then everything as JSON for clients that only show text.
    texts = [payload["message"], json.dumps(payload)]
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text) for text in texts],
        structured_content=payload,
        is_error=is_error,
    )


def _outcome_result(outcome: Outcome) -> types.CallToolResult:
    return _result(asdict(outcome), is_error=outcome.status not in ("COMMITTED", "CLOSED"))


def build_server(gate: Gate, key_types: Mapping[str, str]) -> Server:
    tools: dict[str, types.Tool] = {}
    calls: dict[str, tuple[Contract, str]] = {}
    for contract in gate.contracts.values():
        for tool in _tools(contract, key_types[contract.name]):
            tools[tool.name] = tool
            calls[tool.name] = (contract, tool.name.removeprefix(f"{contract.name}_"))

    async def list_tools(
        context: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[tools[name] for name in sorted(tools)])

    async def ask(contract: Contract, arguments: dict[str, Any]) -> types.CallToolResult:
        rest = dict(arguments)
        key = rest.pop(contract.target.key, None)
        if type(key) is not (int if key_types[contract.name] == "integer" else str):
            return _outcome_result(error("INVALID_ARGS"))
        try:
            question = await gate.ask(contract.name, key, rest)
        except InvalidArgs:
            return _outcome_result(error("INVALID_ARGS"))
        except Exception as failure:  # no details to the agent or the log: they may hold data
            _log.warning("ask failed: %s", type(failure).__name__)
            return _outcome_result(error("ASK_FAILED"))
        return _result(asdict(question), is_error=False)  # a no is an answer too

    async def commit(contract: Contract, arguments: dict[str, Any]) -> types.CallToolResult:
        rest = dict(arguments)
        question_id = rest.pop("question_id", None)
        distinct_from = rest.pop("distinct_from", None)
        if rest or not isinstance(question_id, str) or not isinstance(distinct_from, str | None):
            return _outcome_result(error("INVALID_ARGS"))
        try:
            outcome = await gate.commit(contract.name, question_id, distinct_from)
        except Exception as failure:
            _log.warning("commit failed: %s", type(failure).__name__)
            outcome = error("OUTCOME_UNKNOWN")
        return _outcome_result(outcome)

    async def close(contract: Contract, arguments: dict[str, Any]) -> types.CallToolResult:
        if set(arguments) != {"question_id", "reason"}:
            return _outcome_result(error("INVALID_ARGS"))
        try:
            outcome = await gate.close(contract.name, **arguments)
        except Exception as failure:
            _log.warning("close failed: %s", type(failure).__name__)
            outcome = error("OUTCOME_UNKNOWN")
        return _outcome_result(outcome)

    async def reopened(contract: Contract, arguments: dict[str, Any]) -> types.CallToolResult:
        if arguments:
            return _outcome_result(error("INVALID_ARGS"))
        try:
            question = await gate.reopened(contract.name)
        except Exception as failure:
            _log.warning("reopened failed: %s", type(failure).__name__)
            return _outcome_result(error("ASK_FAILED"))
        return _result(asdict(question), is_error=False)

    handlers = {"ask": ask, "commit": commit, "close": close, "reopened": reopened}

    async def call_tool(
        context: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        if params.name not in calls:
            raise MCPError(types.INVALID_PARAMS, f"unknown tool: {params.name}")
        contract, action = calls[params.name]
        return await handlers[action](contract, params.arguments or {})

    return Server(
        "epoch-gate", version=__version__, on_list_tools=list_tools, on_call_tool=call_tool
    )
