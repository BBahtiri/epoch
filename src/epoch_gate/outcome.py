"""What the agent is told."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from pydantic import JsonValue


@dataclass(frozen=True)
class ReadResult:
    found: bool
    facts: dict[str, JsonValue]
    receipt_id: str | None


def agent_value(value: object) -> JsonValue:
    """A decoded database value as the agent sees it: decimals are text, never floats."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): agent_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [agent_value(item) for item in value]
    if value is None or isinstance(value, bool | int | str):
        return value
    raise TypeError(f"unexpected {type(value).__name__} from the database")


def agent_facts(facts: dict[str, object]) -> dict[str, JsonValue]:
    return {key: agent_value(value) for key, value in facts.items()}
