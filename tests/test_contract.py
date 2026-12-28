from pathlib import Path

import pytest
import yaml

from epoch_gate.contract import (
    ContractError,
    InvalidArgs,
    load_contract,
    load_contracts,
    parse_contract,
)

EXAMPLES = Path(__file__).parent.parent / "examples" / "shop" / "contracts"
RAW = yaml.safe_load((EXAMPLES / "refund_reserve.yaml").read_text(encoding="utf-8"))


def test_example_contract_loads():
    c = load_contract(EXAMPLES / "refund_reserve.yaml")
    assert c.target.table == "shop.orders" and c.guard == ("currency", "status", "hold")


@pytest.mark.parametrize(
    "change",
    [
        {"sql": "drop table x"},  # unknown field
        {"name": "Refund-Reserve"},  # must match ^[a-z][a-z0-9_]{0,40}$
        {"guard": ["total_minor"]},  # not in show
        {"target": {"table": 'orders"; --', "key": "order_id"}},  # schema.table of plain names
        {"args": {**RAW["args"], "question_id": {"type": "string"}}},  # reserved
        {"args": {**RAW["args"], "order_id": {"type": "string"}}},  # the key column
        {"args": {**RAW["args"], "distinct_from": {"type": "string"}}},  # reserved
        {"effect": [], "record": None},  # nothing to write
        {"require": [{"code": "X", "column": "hold", "op": "eq"}]},  # one of value, arg
        {"effect": [{"column": "remaining_minor", "op": "subtract", "arg": "nope"}]},
        {"require": [{"code": "X", "column": "hold", "op": "eq", "value": 1.5}]},  # no floats
        {"effect": [{"column": "status", "op": "add", "value": "a"}]},  # add needs an integer
        {"effect": [{"column": "order_id", "op": "set", "value": "x"}]},  # the key stays
        {"effect": [{"column": "hold", "op": "set", "value": True}] * 2},  # column twice
        {"record": {"table": "shop.refunds", "values": {"order_id": "nope"}}},
        {
            "caps": [
                {
                    "code": "C",
                    "table": "shop.refunds",
                    "sum": "amount_minor",
                    "match": "order_id",
                    "arg": "nope",
                    "max_column": "total_minor",
                }
            ]
        },
    ],
)
def test_bad_contract_is_refused(change):
    with pytest.raises(ContractError):
        parse_contract({**RAW, **change})


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"amount_minor": True},
        {"amount_minor": 0},
        {"amount_minor": 2**63},
        {"amount_minor": "5"},
        {"amount_minor": 5.0},
        {"amount_minor": 5, "note": "x"},
    ],
)
def test_bad_args_are_refused(args):
    with pytest.raises(InvalidArgs):
        parse_contract(RAW).validate_args(args)


@pytest.mark.parametrize("note", ["a\x00b", "\ud800", "x" * 6, 5])
def test_text_the_database_cannot_hold_is_refused(note):
    c = parse_contract(
        {**RAW, "args": {**RAW["args"], "note": {"type": "string", "max_length": 5}}}
    )
    with pytest.raises(InvalidArgs):
        c.validate_args({"amount_minor": 1, "note": note})


def test_good_args_pass_through():
    assert parse_contract(RAW).validate_args({"amount_minor": 5}) == {"amount_minor": 5}


def test_digest_ignores_key_order_and_sees_rule_changes():
    assert parse_contract(RAW).digest() == parse_contract(dict(reversed(RAW.items()))).digest()
    assert parse_contract(RAW).digest() != parse_contract({**RAW, "guard": ["hold"]}).digest()


def test_directory_loads_by_name(tmp_path):
    (tmp_path / "a.yaml").write_text(yaml.safe_dump(RAW), encoding="utf-8")
    assert list(load_contracts(tmp_path)) == ["refund_reserve"]


@pytest.mark.parametrize(
    "files",
    [
        {},  # nothing to serve
        {"a.yaml": "x", "b.yaml": "x"},  # same name twice
    ],
)
def test_bad_directory_is_refused(tmp_path, files):
    for name in files:
        (tmp_path / name).write_text(yaml.safe_dump(RAW), encoding="utf-8")
    with pytest.raises(ContractError):
        load_contracts(tmp_path)


def test_repeated_yaml_key_is_refused(tmp_path):
    # PyYAML would keep the last `guard:` and silently drop the first.
    path = tmp_path / "a.yaml"
    path.write_text(yaml.safe_dump(RAW) + "guard: []\n", encoding="utf-8")
    with pytest.raises(ContractError):
        load_contract(path)


@pytest.mark.parametrize("text", ["- a\n- b\n", "name: [unclosed\n"])
def test_unreadable_contract_is_refused(tmp_path, text):
    path = tmp_path / "a.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ContractError):
        load_contract(path)


CAP = {
    "code": "CAP",
    "table": "shop.refunds",
    "sum": "amount_minor",
    "match": "order_id",
    "arg": "amount_minor",
    "max_column": "total_minor",
}


def test_cap_matching_the_record_loads():
    assert parse_contract({**RAW, "caps": [CAP], "effect": []}).caps[0].code == "CAP"


@pytest.mark.parametrize(
    "record",
    [
        None,
        {"table": "shop.other", "values": {"order_id": "$key", "amount_minor": "amount_minor"}},
        {"table": "shop.refunds", "values": {"order_id": "$key"}},
        {"table": "shop.refunds", "values": {"amount_minor": "amount_minor"}},
    ],
)
def test_cap_that_its_own_writes_would_not_count_is_refused(record):
    # Without the record row, every write would see the same sum and pass the cap.
    with pytest.raises(ContractError):
        parse_contract({**RAW, "caps": [CAP], "record": record})


def test_follow_up_has_defaults_and_does_not_change_the_digest():
    plain = parse_contract({k: v for k, v in RAW.items() if k != "follow_up"})
    assert plain.follow_up.model_dump() == {
        "answer_within_minutes": 30,
        "settle_minutes": 10,
        "keep_days": 30,
    }
    assert plain == parse_contract(RAW)  # the example spells out the defaults
    patient = parse_contract({**RAW, "follow_up": {"answer_within_minutes": 60}})
    assert patient.follow_up.settle_minutes == 10 and patient.digest() == plain.digest()


@pytest.mark.parametrize(
    "follow_up",
    [
        {"answer_within_minutes": 0},
        {"settle_minutes": -1},
        {"keep_days": 0},
        {"answer_within_minutes": 10_081},  # a week is the most
        {"settle_minutes": 10_081},
        {"keep_days": 3_651},
        {"settle_minutes": "10"},
        {"answer_within_minutes": 1440, "keep_days": 1},  # deleted before it is answered
        {"settle_minutes": 1440, "keep_days": 1},  # deleted before it can reopen
        {"remind": True},
    ],
)
def test_bad_follow_up_is_refused(follow_up):
    with pytest.raises(ContractError):
        parse_contract({**RAW, "follow_up": follow_up})


def test_shown_facts_that_nothing_checks_are_named():
    assert parse_contract(RAW).unchecked_facts() == ()
    loose = parse_contract({**RAW, "show": [*RAW["show"], "rate"], "guard": ["hold"]})
    assert loose.unchecked_facts() == ("currency", "status", "rate")
    capped = load_contract(EXAMPLES.parent / "capped" / "refund_capped.yaml")
    assert capped.unchecked_facts() == ()
