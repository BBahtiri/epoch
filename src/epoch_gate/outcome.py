"""What the agent is told."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal

from pydantic import JsonValue

_MESSAGES = {
    "OK": "Done. Do not send this again.",
    "STALE": "Facts changed since you read them. Review `changed`, decide again, "
    "and use the new receipt.",
    "CONTRACT_CHANGED": "The rules for this action changed. Review `current` "
    "and use the new receipt.",
    "RECEIPT_USED": "This receipt already produced a write. Review `current` "
    "before using the new receipt.",
    "POSSIBLE_DUPLICATE": "You already did exactly this recently. If this is a separate action, "
    "send it again with `distinct_from` set to `duplicate_of`.",
    "NOT_FOUND": "The record no longer exists.",
    "BUSY": "The record is busy. Nothing was written. Send the identical call again.",
    "OUTCOME_UNKNOWN": "The result is unknown. Send the identical call again to find out.",
    "READ_FAILED": "The read failed. Nothing was written.",
    "INVALID_ARGS": "The arguments are not valid. Nothing was written.",
    "UNKNOWN_RECEIPT": "Read the record first. Nothing was written.",
    "DB_REFUSED": "The database refused the change. Nothing was written.",
}
_RULE_MESSAGE = "A limit or rule blocks this action."


@dataclass(frozen=True)
class Outcome:
    status: str  # COMMITTED, CONFLICT, REJECTED or ERROR
    code: str
    operation_id: str | None = None
    replayed: bool = False
    current: dict[str, JsonValue] = field(default_factory=dict)
    changed: dict[str, JsonValue] = field(default_factory=dict)
    failing: list[str] = field(default_factory=list)
    receipt_id: str | None = None
    duplicate_of: str | None = None
    message: str = ""

    def stored(self) -> dict[str, object]:
        """What a later identical call gets back."""
        kept = asdict(self)
        del kept["replayed"]
        return kept


def outcome(
    status: str,
    code: str,
    *,
    operation_id: str | None = None,
    current: dict[str, JsonValue] | None = None,
    changed: dict[str, JsonValue] | None = None,
    failing: list[str] | None = None,
    receipt_id: str | None = None,
    duplicate_of: str | None = None,
) -> Outcome:
    # A contract's own rule codes all share one message.
    message = _RULE_MESSAGE if status == "REJECTED" and code != "NOT_FOUND" else _MESSAGES[code]
    return Outcome(
        status=status,
        code=code,
        operation_id=operation_id,
        current=current or {},
        changed=changed or {},
        failing=failing or [],
        receipt_id=receipt_id,
        duplicate_of=duplicate_of,
        message=message,
    )


def error(code: str) -> Outcome:
    """Nothing was recorded."""
    return outcome("ERROR", code)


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
