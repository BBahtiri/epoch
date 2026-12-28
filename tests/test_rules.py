"""One SQL text tests a contract's rules, for an ask, a write and the watch."""

import pytest
from helpers import sql

from epoch_gate.catalog import column_types
from epoch_gate.contract import parse_contract
from epoch_gate.rules import failing_sql, fixed_values

RULES = [
    {"code": "V", "column": "v", "op": "eq", "arg": "want"},
    {"code": "F", "column": "v", "op": "eq", "value": "abc"},
    {"code": "S", "column": "small", "op": "gte", "arg": "n"},
    {"code": "N", "column": "num", "op": "gte", "arg": "n"},
    {"code": "B", "column": "b", "op": "eq", "arg": "yes"},
]


def contract(require):
    return parse_contract(
        {
            "name": "t",
            "description": "d",
            "target": {"table": "shop.a", "key": "id"},
            "show": ["v"],
            "args": {
                "want": {"type": "string"},
                "n": {"type": "integer"},
                "yes": {"type": "boolean"},
            },
            "require": require,
            "effect": [{"column": "small", "op": "set", "value": 1}],
        }
    )


async def failing(pool, contract, args):
    async with pool.acquire() as conn:
        test = failing_sql(contract, await column_types(conn, contract), "v.args", "v.fixed")
        return await conn.fetchval(
            f"select {test} from shop.a as t "
            "cross join (select $1::jsonb as args, $2::jsonb as fixed) as v",
            args,
            fixed_values(contract),
        )


@pytest.mark.parametrize("column", ["text", "varchar(3)", "character(3)", "shop.mood", "shop.word"])
async def test_every_broken_rule_is_named(pool, column):
    await sql(
        "create type shop.mood as enum ('abc', 'abd', 'abcd'); create domain shop.word as text;"
        f"create table shop.a (id integer primary key, v {column}, small smallint, "
        "num numeric(6, 2), b boolean); insert into shop.a values (1, 'abc', 7, 7.5, true)"
    )
    c = contract(RULES)
    assert await failing(pool, c, {"want": "abc", "n": 7, "yes": True}) == []
    assert await failing(pool, c, {"want": "abd", "n": 2**40, "yes": False}) == ["V", "S", "N", "B"]
    assert await failing(pool, c, {"want": "abcd", "n": 1, "yes": True}) == ["V"]  # not cut to abc
    await sql("update shop.a set v = null, small = null")
    assert await failing(pool, c, {"want": "abc", "n": 1, "yes": True}) == ["V", "F", "S"]


async def test_an_argument_of_another_type_fails_its_rule(pool):
    # Stored questions outlive the contract that they were asked under.
    await sql("create table shop.a (id integer primary key, v uuid, small int, num int, b boolean)")
    await sql("insert into shop.a values (1, gen_random_uuid(), 7, 7, true)")
    c = contract([RULES[0], RULES[2], RULES[4]])
    assert await failing(pool, c, {"want": 5, "n": "7", "yes": "true"}) == ["V", "S", "B"]
    assert await failing(pool, c, {}) == ["V", "S", "B"]


async def test_no_rules_and_no_fixed_values(pool):
    await sql("create table shop.a (id integer primary key, v text, small int)")
    await sql("insert into shop.a values (1, 'x', 7)")
    assert await failing(pool, contract([]), {"want": "x", "n": 1, "yes": True}) == []
    assert await failing(pool, contract([RULES[2]]), {"want": "x", "n": 9, "yes": True}) == ["S"]
