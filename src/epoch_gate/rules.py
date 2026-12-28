"""The SQL that names every failing rule. An ask, a write and the watch all use it."""

from __future__ import annotations

from collections.abc import Mapping

from .catalog import kind_of
from .contract import Contract, Scalar
from .db import quote_name, quote_table

_OPERATORS = {"eq": "=", "ne": "<>", "gte": ">=", "lte": "<="}


def fixed_values(contract: Contract) -> list[Scalar | None]:
    """The rules' own values, in the order of `require`. Null where a rule uses an argument."""
    return [rule.value for rule in contract.require]


def failing_sql(
    contract: Contract, types: Mapping[str, str], args: str, fixed: str, *, lenient: bool = False
) -> str:
    """An expression of type text[]: the codes of the rules and caps that row `t` breaks.

    `args` and `fixed` are SQL expressions of type jsonb. A test that is not true fails, so
    NULL breaks every rule. PostgreSQL refuses a parameter that a statement never uses, and a
    contract may use neither, so pass columns of a joined row instead of parameters.

    A text that its column cannot hold, such as an unknown enum label, is an error for one
    question. With `lenient` it only fails its rule, so that it cannot stop a test of many.
    """
    tests = []
    for index, rule in enumerate(contract.require):
        source = f"{fixed} -> {index}" if rule.arg is None else f"{args} -> '{rule.arg}'"
        kind = kind_of(contract, rule.value, rule.arg)
        operand = _operand(source, kind, types[rule.column], lenient)
        tests.append((rule.code, f"t.{quote_name(rule.column)} {_OPERATORS[rule.op]} {operand}"))
    for cap in contract.caps:
        spent = (
            f"select sum(c.{quote_name(cap.sum)}) from {quote_table(cap.table)} as c "
            f"where c.{quote_name(cap.match)} = t.{quote_name(contract.target.key)}"
        )
        amount = _operand(f"{args} -> '{cap.arg}'", int, "", lenient)
        total = f"coalesce(({spent}), 0) + {amount}"
        tests.append((cap.code, f"{total} <= t.{quote_name(cap.max_column)}"))
    codes = ", ".join(f"case when ({test}) is not true then '{code}' end" for code, test in tests)
    return f"array_remove(array[{codes}]::text[], null)"


def cast_or_null(text: str, sql_type: str) -> str:
    name = sql_type.replace("'", "''")
    return f"case when pg_input_is_valid({text}, '{name}') then ({text})::{sql_type} end"


def _operand(source: str, kind: type, column_type: str, lenient: bool) -> str:
    """A stored value as SQL, or NULL if it has another type: a stored question outlives the
    contract that it was asked under, and a failing cast would stop every other test as well."""
    # Text takes the column's type, because enums and UUIDs do not compare with text.
    json_type, sql_type = {
        int: ("number", "bigint"),
        bool: ("boolean", "boolean"),
        str: ("string", column_type),
    }[kind]
    text = f"(({source}) #>> '{{}}')"
    value = cast_or_null(text, sql_type) if lenient and kind is str else f"{text}::{sql_type}"
    return f"case jsonb_typeof({source}) when '{json_type}' then {value} end"
