"""Check a contract against the real database, so that problems show before an agent does."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .contract import BooleanArg, Cap, Contract, IntegerArg, StringArg
from .db import Conn

_INTEGER_TYPES = {"int2", "int4", "int8", "numeric"}
_TEXT_TYPES = {"text", "varchar", "bpchar", "uuid"}
_KEY_TYPES = {"text": "string", "varchar": "string", "uuid": "string",
              "int2": "integer", "int4": "integer", "int8": "integer"}  # fmt: skip
_LEDGER_PRIVILEGES = {
    "epoch.questions": ("SELECT", "INSERT", "UPDATE"),
    "epoch.operations": ("SELECT", "INSERT", "UPDATE"),
}
_WATCH_PRIVILEGES = {
    "epoch.questions": ("SELECT", "UPDATE", "DELETE"),
    "epoch.operations": ("SELECT", "DELETE"),
}


@dataclass(frozen=True)
class _Column:
    number: int
    type: str  # the name of its base type
    is_enum: bool
    sql_type: str  # its own type, to cast to


@dataclass(frozen=True)
class _Table:
    oid: int
    name: str
    columns: dict[str, _Column]


async def _find_table(conn: Conn, name: str) -> _Table | str:
    """The table and its columns, or the reason it cannot be used."""
    schema, _, table = name.partition(".")
    row = await conn.fetchrow(
        "select c.oid, c.relkind::text as kind from pg_class c "
        "join pg_namespace n on n.oid = c.relnamespace where n.nspname = $1 and c.relname = $2",
        schema,
        table,
    )
    if row is None:
        return f"table {name} does not exist"
    if row["kind"] not in ("r", "p"):
        return f"{name} is not a table"
    columns = await conn.fetch(
        "select a.attname as name, a.attnum as number, b.typname as type, "
        "b.typtype = 'e' as is_enum, "
        # Without its length: casting to varchar(3) would cut a longer text and call it equal.
        "format_type(a.atttypid, -1) as sql_type from pg_attribute a "
        "join pg_type t on t.oid = a.atttypid "
        "join pg_type b on b.oid = case when t.typbasetype = 0 then t.oid else t.typbasetype end "
        "where a.attrelid = $1 and a.attnum > 0 and not a.attisdropped",
        row["oid"],
    )
    return _Table(
        oid=row["oid"],
        name=name,
        columns={
            c["name"]: _Column(c["number"], c["type"], c["is_enum"], c["sql_type"]) for c in columns
        },
    )


def kind_of(contract: Contract, value: object, arg: str | None) -> type:
    """Whether an operand is an integer, text or boolean."""
    if arg is None:
        return type(value)
    spec = contract.args[arg]
    return {IntegerArg: int, StringArg: str, BooleanArg: bool}[type(spec)]


def _type_problem(table: _Table, column: str, kind: type) -> str | None:
    found = table.columns[column]
    fits = {
        int: found.type in _INTEGER_TYPES,
        str: found.type in _TEXT_TYPES or found.is_enum,
        bool: found.type == "bool",
    }[kind]
    if fits:
        return None
    wanted = {int: "an integer", str: "text", bool: "a boolean"}[kind]
    return f"{table.name}.{column} ({found.type}) does not take {wanted}"


class _Checker:
    def __init__(self, conn: Conn, *, writes: bool) -> None:
        self.conn = conn
        self.writes = writes  # the watch only reads the application's tables
        self.problems: list[str] = []

    async def table(self, name: str) -> _Table | None:
        found = await _find_table(self.conn, name)
        if isinstance(found, str):
            self.problems.append(found)
            return None
        schema = name.partition(".")[0]
        if not await self.conn.fetchval("select has_schema_privilege($1, 'USAGE')", schema):
            self.problems.append(f"no USAGE privilege on schema {schema}")
        return found

    def has_column(self, table: _Table, column: str) -> bool:
        if column in table.columns:
            return True
        self.problems.append(f"column {table.name}.{column} does not exist")
        return False

    def check_type(self, table: _Table, column: str, kind: type) -> None:
        problem = _type_problem(table, column, kind)
        if problem:
            self.problems.append(problem)

    async def privilege(self, table: _Table, column: str, privilege: str) -> None:
        if privilege != "SELECT" and not self.writes:
            return
        number = table.columns[column].number
        if not await self.conn.fetchval(
            "select has_column_privilege($1::oid, $2::smallint, $3)", table.oid, number, privilege
        ):
            self.problems.append(f"no {privilege} privilege on {table.name}.{column}")

    async def target(self, contract: Contract) -> None:
        table = await self.table(contract.target.table)
        if table is None:
            return
        key = contract.target.key
        if self.has_column(table, key):
            await self.privilege(table, key, "SELECT")
            await self._check_key(table, key)
        read = [*contract.show, *(rule.column for rule in contract.require)]
        read += [cap.max_column for cap in contract.caps]
        for column in dict.fromkeys(read):
            if self.has_column(table, column):
                await self.privilege(table, column, "SELECT")
        for rule in contract.require:
            if rule.column in table.columns:
                self.check_type(table, rule.column, kind_of(contract, rule.value, rule.arg))
        for cap in contract.caps:
            if cap.max_column in table.columns:
                self.check_type(table, cap.max_column, int)
        for effect in contract.effect:
            if self.has_column(table, effect.column):
                await self.privilege(table, effect.column, "UPDATE")
                self.check_type(table, effect.column, kind_of(contract, effect.value, effect.arg))
        # Locking a row also needs UPDATE on at least one column.
        if (
            self.writes
            and not contract.effect
            and not await self.conn.fetchval(
                "select has_any_column_privilege($1::oid, 'UPDATE')", table.oid
            )
        ):
            self.problems.append(f"no UPDATE privilege on {table.name}")

    async def _check_key(self, table: _Table, key: str) -> None:
        column = table.columns[key]
        if column.type not in _KEY_TYPES:
            self.problems.append(f"{table.name}.{key} must be text, varchar, uuid or an integer")
        unique = await self.conn.fetchval(
            "select exists (select 1 from pg_index where indrelid = $1::oid and indisunique "
            "and indisvalid and indpred is null and indnkeyatts = 1 and indkey[0] = $2::smallint)",
            table.oid,
            column.number,
        )
        if not unique:
            self.problems.append(f"{table.name}.{key} is not unique")

    async def record(self, contract: Contract) -> None:
        if contract.record is None:
            return
        table = await self.table(contract.record.table)
        if table is None:
            return
        for column, source in contract.record.values.items():
            if not self.has_column(table, column):
                continue
            await self.privilege(table, column, "INSERT")
            if source == "$operation_id":
                self.check_type(table, column, str)
            elif source != "$key":
                self.check_type(table, column, kind_of(contract, None, source))

    async def caps(self, contract: Contract) -> None:
        target = await _find_table(self.conn, contract.target.table)
        for cap in contract.caps:
            table = await self.table(cap.table)
            if table is None:
                continue
            if isinstance(target, _Table):
                await self._check_lock(contract, target, table, cap)
            if await self.conn.fetchval("select row_security_active($1::oid)", table.oid):
                self.problems.append(
                    f"cap {cap.code} cannot be trusted: row-level security on {cap.table} "
                    "can hide rows from this role"
                )
            for column in (cap.sum, cap.match):
                if self.has_column(table, column):
                    await self.privilege(table, column, "SELECT")
            if cap.sum in table.columns:
                self.check_type(table, cap.sum, int)

    async def _check_lock(
        self, contract: Contract, target: _Table, child: _Table, cap: Cap
    ) -> None:
        """Only a foreign key makes another system's insert wait for the row lock."""
        key = contract.target.key
        if key not in target.columns or cap.match not in child.columns:
            return  # already reported
        locks = await self.conn.fetchval(
            "select exists (select 1 from pg_constraint as c where c.contype = 'f' "
            "and not c.condeferrable and c.conrelid = $1::oid and c.confrelid = $2::oid "
            "and c.conkey = array[$3::smallint] and c.confkey = array[$4::smallint] "
            # From PostgreSQL 18 a key can be declared but not enforced, and locks nothing.
            "and coalesce((to_jsonb(c) ->> 'conenforced')::boolean, true))",
            child.oid,
            target.oid,
            child.columns[cap.match].number,
            target.columns[key].number,
        )
        if not locks:
            self.problems.append(
                f"cap {cap.code} needs a foreign key, not deferrable, from "
                f"{child.name}.{cap.match} to {target.name}.{key}"
            )

    async def ledger(self) -> None:
        needed = _LEDGER_PRIVILEGES if self.writes else _WATCH_PRIVILEGES
        for name, privileges in needed.items():
            table = await _find_table(self.conn, name)
            if isinstance(table, str):
                self.problems.append("the epoch schema is missing: run `epoch-gate init`")
                return
            for privilege in privileges:
                if not await self.conn.fetchval(
                    "select has_table_privilege($1::oid, $2)", table.oid, privilege
                ):
                    self.problems.append(f"no {privilege} privilege on {name}")


async def check_contract(conn: Conn, contract: Contract, *, watch: bool = False) -> list[str]:
    """Every reason this contract would not work here, for serving it or for watching it.
    An empty list means it fits."""
    checker = _Checker(conn, writes=not watch)
    await checker.target(contract)
    if not watch:
        await checker.record(contract)
        await checker.caps(contract)
    await checker.ledger()
    return list(dict.fromkeys(checker.problems))


async def _target(conn: Conn, contract: Contract) -> _Table:
    table = await _find_table(conn, contract.target.table)
    if isinstance(table, str):
        raise LookupError(table)
    return table


async def key_type(conn: Conn, contract: Contract) -> Literal["string", "integer"]:
    table = await _target(conn, contract)
    found = _KEY_TYPES[table.columns[contract.target.key].type]
    return "integer" if found == "integer" else "string"


async def column_types(conn: Conn, contract: Contract) -> dict[str, str]:
    """The SQL type of every column of the target table."""
    table = await _target(conn, contract)
    return {name: column.sql_type for name, column in table.columns.items()}
