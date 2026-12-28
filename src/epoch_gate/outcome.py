"""What the agent is told."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal

from pydantic import JsonValue

CLOSE_REASONS = ("blocked", "customer_withdrew", "other")

_MESSAGES = {
    "OK": "Done. Do not send this again.",
    "NOTED": "Noted. Nothing was written.",
    "STALE": "Facts changed since you asked. Review `changed`, decide again, "
    "and use the new question_id.",
    "CONTRACT_CHANGED": "The rules for this action changed. Review `current` "
    "and use the new question_id.",
    "QUESTION_OUTDATED": "The arguments for this action changed, and this question no longer fits "
    "them. Nothing was written. Ask again.",
    "QUESTION_USED": "This question already produced a write. For a separate action, ask again.",
    "QUESTION_CLOSED": "This question was closed. Nothing was written. If it is wanted after all, "
    "ask again.",
    "QUESTION_REPLACED": "A newer question took the place of this one. Nothing was written. "
    "Ask again.",
    "POSSIBLE_DUPLICATE": "A write like this already went through. If yours is a separate action, "
    "send it again with `distinct_from` set to `duplicate_of`.",
    "NOT_FOUND": "The record no longer exists.",
    "BUSY": "The record is busy. Nothing was written. Send the identical call again.",
    "OUTCOME_UNKNOWN": "The result is unknown. Send the identical call again to find out.",
    "ASK_FAILED": "The question was not answered. Nothing was written. Ask again.",
    "INVALID_ARGS": "The arguments are not valid. Nothing was written.",
    "UNKNOWN_QUESTION": "Ask first. Nothing was written.",
    "DB_REFUSED": "The database refused the change. Nothing was written.",
}
_RULE_MESSAGE = "A limit or rule blocks this action."


_ALLOWED = (
    "The rules allow this. Commit with this question_id, or close it if it should not happen."
)
_BLOCKED = "The rules block this, see `failing`."
_WATCHED = " The question stays on file and comes back if the reasons go away."


@dataclass(frozen=True)
class Question:
    """The answer to an ask."""

    found: bool
    allowed: bool = False
    failing: list[str] = field(default_factory=list)
    facts: dict[str, JsonValue] = field(default_factory=dict)
    question_id: str | None = None
    message: str = "No such record. Nothing was stored."


def answer(
    question_id: str, failing: list[str], facts: dict[str, JsonValue], *, watched: bool
) -> Question:
    blocked = _BLOCKED + _WATCHED if watched else _BLOCKED
    return Question(
        found=True,
        allowed=not failing,
        failing=failing,
        facts=facts,
        question_id=question_id,
        message=blocked if failing else _ALLOWED,
    )


@dataclass(frozen=True)
class Reopened:
    """An earlier refusal whose reasons have gone."""

    found: bool
    question_id: str | None = None
    key: str | int | None = None
    args: dict[str, JsonValue] = field(default_factory=dict)
    facts: dict[str, JsonValue] = field(default_factory=dict)
    first_asked_at: str | None = None
    message: str = "Nothing to follow up."


REOPENED = (
    "An earlier no can now be a yes. Check that it is still wanted, then commit or close this "
    "question_id."
)


@dataclass(frozen=True)
class Outcome:
    status: str  # COMMITTED, CONFLICT, REJECTED, CLOSED or ERROR
    code: str
    operation_id: str | None = None
    replayed: bool = False
    current: dict[str, JsonValue] = field(default_factory=dict)
    changed: dict[str, JsonValue] = field(default_factory=dict)
    failing: list[str] = field(default_factory=list)
    question_id: str | None = None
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
    question_id: str | None = None,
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
        question_id=question_id,
        duplicate_of=duplicate_of,
        message=message,
    )


def error(code: str) -> Outcome:
    """Nothing was recorded."""
    return outcome("ERROR", code)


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
