"""Command line: `epoch-gate init | check | serve | report`. The database comes from EPOCH_DSN."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import asyncpg
from mcp.server.stdio import stdio_server

from .catalog import check_contract, key_type
from .contract import Contract, ContractError, is_storable_text, load_contracts
from .db import OldLedger, create_pool, install
from .gate import Gate
from .report import as_text, build_report
from .server import build_server


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="epoch-gate", description="Guarded writes for agents. Set EPOCH_DSN."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="create the epoch schema")
    check = commands.add_parser("check", help="check contracts against the database")
    serve = commands.add_parser("serve", help="serve the contracts as MCP tools over stdio")
    report = commands.add_parser("report", help="show how the questions ended")
    for command in (check, serve, report):
        command.add_argument("--contracts", type=Path, required=True, metavar="DIR")
    serve.add_argument("--principal", required=True, help="the identity this server writes as")
    return parser


async def _problems(pool: asyncpg.Pool, contracts: dict[str, Contract]) -> list[str]:
    async with pool.acquire() as conn:
        return [
            f"{name}: {problem}"
            for name, contract in contracts.items()
            for problem in await check_contract(conn, contract)
        ]


async def _run(args: argparse.Namespace, dsn: str) -> int:
    contracts = {} if args.command == "init" else load_contracts(args.contracts)
    pool = await create_pool(dsn)
    try:
        if args.command == "init":
            async with pool.acquire() as conn:
                await install(conn)
            print("epoch schema is ready", file=sys.stderr)
            return 0
        if args.command == "report":
            async with pool.acquire() as conn:
                print(as_text([await build_report(conn, c) for c in contracts.values()]))
            return 0
        problems = await _problems(pool, contracts)
        if problems:
            print("\n".join(problems), file=sys.stderr)
            return 1
        if args.command == "check":
            for name, contract in contracts.items():
                for column in contract.unchecked_facts():
                    warning = f"nothing checks {column}, so a change to it goes unnoticed"
                    print(f"warning: {name}: {warning}", file=sys.stderr)
            print(f"contracts that fit: {', '.join(contracts)}", file=sys.stderr)
            return 0
        async with pool.acquire() as conn:
            key_types = {name: await key_type(conn, c) for name, c in contracts.items()}
        server = build_server(Gate(pool, contracts, args.principal), key_types)
        # stdout belongs to the protocol from here on.
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
        return 0
    finally:
        await pool.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    dsn = os.environ.get("EPOCH_DSN")
    if not dsn:
        print("Set EPOCH_DSN to the PostgreSQL connection string.", file=sys.stderr)
        return 2
    if args.command == "serve" and not (args.principal and is_storable_text(args.principal)):
        print("--principal must be a non-empty name", file=sys.stderr)
        return 2
    try:
        return asyncio.run(_run(args, dsn))
    except (ContractError, OldLedger) as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
        # The type and message of a connection error, never the connection string.
        print(f"database: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
