"""A contract describes one action on one existing table, as data only."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    model_validator,
)

INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1
RESERVED_ARGS = ("question_id", "distinct_from")

_PLAIN = r"[A-Za-z_][A-Za-z0-9_]{0,62}"
Name = Annotated[str, Field(pattern=rf"^{_PLAIN}$")]
TableName = Annotated[str, Field(pattern=rf"^{_PLAIN}\.{_PLAIN}$")]
Code = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{0,40}$")]
Int64 = Annotated[StrictInt, Field(ge=INT64_MIN, le=INT64_MAX)]
Scalar = StrictBool | Int64 | StrictStr


class ContractError(ValueError):
    """The contract cannot be used."""


class InvalidArgs(ValueError):
    """A call's arguments do not fit the contract."""


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Target(_Frozen):
    table: TableName
    key: Name


class IntegerArg(_Frozen):
    type: Literal["integer"]
    minimum: Int64 | None = None
    maximum: Int64 | None = None


class StringArg(_Frozen):
    type: Literal["string"]
    max_length: Annotated[StrictInt, Field(ge=1)] | None = None


class BooleanArg(_Frozen):
    type: Literal["boolean"]


Arg = Annotated[IntegerArg | StringArg | BooleanArg, Field(discriminator="type")]


class _Operation(_Frozen):
    """One column compared with, or changed by, a fixed value or an argument."""

    column: Name
    value: Scalar | None = None
    arg: Name | None = None

    @model_validator(mode="after")
    def _one_operand(self) -> _Operation:
        if (self.value is None) == (self.arg is None):
            raise ValueError("needs exactly one of value, arg")
        return self


class Rule(_Operation):
    code: Code
    op: Literal["eq", "ne", "gte", "lte"]


class Effect(_Operation):
    op: Literal["set", "add", "subtract"]


class Cap(_Frozen):
    code: Code
    table: TableName
    sum: Name
    match: Name
    arg: Name
    max_column: Name


class Record(_Frozen):
    table: TableName
    values: dict[Name, str]  # column -> "$key", "$operation_id" or an argument name


class FollowUp(_Frozen):
    """How long Epoch waits, in the life of a refusal."""

    answer_within_minutes: Annotated[StrictInt, Field(ge=1, le=10_080)] = 30
    settle_minutes: Annotated[StrictInt, Field(ge=0, le=10_080)] = 10
    keep_days: Annotated[StrictInt, Field(ge=1, le=3_650)] = 30

    @model_validator(mode="after")
    def _kept_long_enough(self) -> FollowUp:
        if self.keep_days * 24 * 60 <= max(self.answer_within_minutes, self.settle_minutes):
            raise ValueError("keep_days must be longer than answer_within_minutes, settle_minutes")
        return self


class Contract(_Frozen):
    name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")]
    description: str
    target: Target
    show: tuple[Name, ...]
    guard: tuple[Name, ...] = ()
    args: dict[Name, Arg] = Field(default_factory=dict)
    require: tuple[Rule, ...] = ()
    caps: tuple[Cap, ...] = ()
    effect: tuple[Effect, ...] = ()
    record: Record | None = None
    duplicate_window_minutes: Annotated[StrictInt, Field(ge=0)] = 10
    follow_up: FollowUp = FollowUp()

    @model_validator(mode="after")
    def _consistent(self) -> Contract:
        for name in RESERVED_ARGS:
            if name in self.args:
                raise ValueError(f"argument name {name} is reserved")
        if self.target.key in self.args:
            raise ValueError(f"argument {self.target.key} has the name of the key column")
        for column in self.guard:
            if column not in self.show:
                raise ValueError(f"guard column {column} is not in show")
        if not self.effect and self.record is None:
            raise ValueError("a contract needs an effect or a record")
        uses: tuple[Rule | Effect | Cap, ...] = (*self.require, *self.effect, *self.caps)
        for item in uses:
            if item.arg is not None and item.arg not in self.args:
                raise ValueError(f"unknown argument {item.arg}")
        self._check_effects()
        self._check_record()
        self._check_caps()
        return self

    def _check_effects(self) -> None:
        columns = [effect.column for effect in self.effect]
        if len(columns) != len(set(columns)):
            raise ValueError("effect changes a column twice")
        if self.target.key in columns:
            raise ValueError("effect must not change the key column")
        for effect in self.effect:
            if effect.op == "set":
                continue
            number = (
                type(effect.value) is int
                if effect.arg is None
                else isinstance(self.args[effect.arg], IntegerArg)
            )
            if not number:
                raise ValueError(f"{effect.op} on {effect.column} needs an integer")

    def _check_record(self) -> None:
        if self.record is None:
            return
        for column, source in self.record.values.items():
            if source not in ("$key", "$operation_id") and source not in self.args:
                raise ValueError(f"record column {column} has an unknown source {source}")

    def _check_caps(self) -> None:
        for cap in self.caps:
            if not isinstance(self.args[cap.arg], IntegerArg):
                raise ValueError(f"cap {cap.code} needs an integer argument")
            written = self.record
            if (
                written is None
                or written.table != cap.table
                or written.values.get(cap.match) != "$key"
                or written.values.get(cap.sum) != cap.arg
            ):
                raise ValueError(
                    f"cap {cap.code} needs a record that writes {cap.table}.{cap.match} = $key "
                    f"and {cap.table}.{cap.sum} = {cap.arg}"
                )

    def unchecked_facts(self) -> tuple[str, ...]:
        """Shown columns that may change between question and write without anyone noticing."""
        checked = {*self.guard, *(rule.column for rule in self.require)}
        checked |= {cap.max_column for cap in self.caps}
        return tuple(column for column in self.show if column not in checked)

    def digest(self) -> str:
        """Names the rules. Waiting times are not rules, so changing them keeps questions valid."""
        rules = self.model_dump(mode="json", exclude={"follow_up"})
        canonical = json.dumps(rules, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    def accepts(self, args: Mapping[str, object]) -> bool:
        """Whether a question asked under an earlier contract could still be written."""
        try:
            self.validate_args(args)
        except InvalidArgs:
            return False
        return True

    def validate_args(self, raw: Mapping[str, object]) -> dict[str, int | str | bool]:
        unknown = sorted(set(raw) - set(self.args))
        if unknown:
            raise InvalidArgs(f"unknown argument: {unknown[0]!r}")
        checked: dict[str, int | str | bool] = {}
        for name, spec in self.args.items():
            if name not in raw:
                raise InvalidArgs(f"missing argument: {name}")
            checked[name] = _check_value(name, spec, raw[name])
        return checked


def is_storable_text(text: str) -> bool:
    """PostgreSQL holds neither NUL characters nor unpaired surrogates."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return "\x00" not in text


def _check_value(
    name: str, spec: IntegerArg | StringArg | BooleanArg, value: object
) -> int | str | bool:
    if isinstance(spec, IntegerArg):
        low = INT64_MIN if spec.minimum is None else spec.minimum
        high = INT64_MAX if spec.maximum is None else spec.maximum
        if type(value) is not int or not low <= value <= high:
            raise InvalidArgs(f"{name} must be an integer from {low} to {high}")
        return value
    if isinstance(spec, StringArg):
        if type(value) is not str or not is_storable_text(value):
            raise InvalidArgs(f"{name} must be text")
        if spec.max_length is not None and len(value) > spec.max_length:
            raise InvalidArgs(f"{name} must be at most {spec.max_length} characters")
        return value
    if type(value) is not bool:
        raise InvalidArgs(f"{name} must be true or false")
    return value


def parse_contract(data: Mapping[str, object]) -> Contract:
    try:
        return Contract.model_validate(data)
    except ValidationError as error:
        raise ContractError(str(error)) from error


class _UniqueKeyLoader(yaml.SafeLoader):
    """PyYAML keeps the last of two equal keys, which would silently drop a rule."""


def _construct_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode) -> dict[object, object]:
    keys = [key.value for key, _ in node.value if isinstance(key, yaml.ScalarNode)]
    for key in keys:
        if keys.count(key) > 1:
            message = f"duplicate key: {key}"
            raise yaml.MarkedYAMLError(problem=message, problem_mark=node.start_mark)
    return loader.construct_mapping(node, deep=True)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def load_contract(path: Path) -> Contract:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise ContractError(f"{path}: {error}") from error
    if not isinstance(data, dict):
        raise ContractError(f"{path}: a contract is a mapping")
    try:
        return parse_contract(data)
    except ContractError as error:
        raise ContractError(f"{path}: {error}") from error


def load_contracts(directory: Path) -> dict[str, Contract]:
    paths = sorted([*directory.glob("*.yaml"), *directory.glob("*.yml")])
    if not paths:
        raise ContractError(f"no .yaml contracts in {directory}")
    contracts: dict[str, Contract] = {}
    for path in paths:
        contract = load_contract(path)
        if contract.name in contracts:
            raise ContractError(f"{path}: a second contract named {contract.name}")
        contracts[contract.name] = contract
    return contracts
