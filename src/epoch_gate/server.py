"""The MCP face of the gate: one read tool and one commit tool per contract."""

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
from .contract import BooleanArg, Contract, IntegerArg, StringArg
from .gate import Gate
from .outcome import Outcome, error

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
    key = contract.target.key
    read = types.Tool(
        name=f"{contract.name}_read",
        description=f"{contract.description} Returns the current facts and a receipt_id "
        f"for {contract.name}_commit.",
        input_schema=_object_schema({key: {"type": key_type}}, [key]),
        annotations=types.ToolAnnotations(read_only_hint=True),
    )
    properties = {
        "receipt_id": {"type": "string", "description": f"From {contract.name}_read."},
        **{name: _argument_schema(spec) for name, spec in contract.args.items()},
        "distinct_from": {
            "type": "string",
            "description": "Only to confirm a POSSIBLE_DUPLICATE: its duplicate_of value.",
        },
    }
    commit = types.Tool(
        name=f"{contract.name}_commit",
        description=f"{contract.description} Writes only if the facts read with receipt_id "
        "still hold. Sending the identical call again never writes twice.",
        input_schema=_object_schema(properties, ["receipt_id", *contract.args]),
        annotations=types.ToolAnnotations(read_only_hint=False, idempotent_hint=True),
    )
    return [commit, read]


def _result(payload: dict[str, Any], *, is_error: bool) -> types.CallToolResult:
    # The message comes first, then everything as JSON for clients that only show text.
    texts = [payload["message"]] if "message" in payload else []
    texts.append(json.dumps(payload))
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text) for text in texts],
        structured_content=payload,
        is_error=is_error,
    )


def _outcome_result(outcome: Outcome) -> types.CallToolResult:
    return _result(asdict(outcome), is_error=outcome.status != "COMMITTED")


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

    async def read(contract: Contract, arguments: dict[str, Any]) -> types.CallToolResult:
        key = contract.target.key
        wanted = int if key_types[contract.name] == "integer" else str
        if set(arguments) != {key} or type(arguments[key]) is not wanted:
            return _outcome_result(error("INVALID_ARGS"))
        try:
            found = await gate.read(contract.name, arguments[key])
        except Exception as failure:  # no details to the agent or the log: they may hold data
            _log.warning("read failed: %s", type(failure).__name__)
            return _outcome_result(error("READ_FAILED"))
        return _result(asdict(found), is_error=False)

    async def commit(contract: Contract, arguments: dict[str, Any]) -> types.CallToolResult:
        rest = dict(arguments)
        receipt_id = rest.pop("receipt_id", None)
        distinct_from = rest.pop("distinct_from", None)
        if not isinstance(receipt_id, str) or not isinstance(distinct_from, str | None):
            return _outcome_result(error("INVALID_ARGS"))
        try:
            outcome = await gate.commit(contract.name, receipt_id, rest, distinct_from)
        except Exception as failure:
            _log.warning("commit failed: %s", type(failure).__name__)
            outcome = error("OUTCOME_UNKNOWN")
        return _outcome_result(outcome)

    async def call_tool(
        context: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        if params.name not in calls:
            raise MCPError(types.INVALID_PARAMS, f"unknown tool: {params.name}")
        contract, action = calls[params.name]
        handler = read if action == "read" else commit
        return await handler(contract, params.arguments or {})

    return Server(
        "epoch-gate", version=__version__, on_list_tools=list_tools, on_call_tool=call_tool
    )
