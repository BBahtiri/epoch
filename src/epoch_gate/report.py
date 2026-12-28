"""What a person should know: how the questions ended, and which need a look."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from .cases import STATE
from .contract import Contract
from .db import Conn

_SHOWN = 50
_LABELS = {
    "written": "written",
    "open": "open, the agent may still write",
    "blocked": "blocked, retested by `watch`",
    "reopened": "reopened, waiting for the agent",
    "offered": "reopened, now with the agent",
    "given_up": "reopened three times without an answer",
    "unexplained": "allowed, but nothing was written",
    "declined": "closed by the agent for another reason",
    "withdrawn": "withdrawn by the customer",
    "superseded": "asked again, or overtaken by a write",
}
_HEADINGS = {
    "unexplained": "The rules allowed these, but nothing was written:",
    "reopened": "Reopened, not picked up yet:",
    "given_up": "Reopened three times, please take over:",
}


@dataclass(frozen=True)
class Listed:
    question_id: str
    principal: str
    key: str
    args: dict[str, object]
    first_asked_at: str


@dataclass(frozen=True)
class Report:
    contract: str
    counts: dict[str, int]
    listed: dict[str, list[Listed]]
    watched: bool = True


async def build_report(conn: Conn, contract: Contract) -> Report:
    rows = await conn.fetch(
        "with cases as (select q.question_id, q.principal, q.target_key, q.args, "
        f"f.created_at as first_asked_at, {STATE} as state from epoch.questions as q "
        "join epoch.questions as f on f.question_id = q.case_id "
        "where q.contract = $1 and q.successor is null), "
        "numbered as (select *, count(*) over (partition by state) as total, "
        "row_number() over (partition by state order by first_asked_at, question_id) as number "
        "from cases) "
        "select * from numbered where number = 1 or (state = any($2::text[]) and number <= $3) "
        "order by state, number",
        contract.name,
        list(_HEADINGS),
        _SHOWN,
    )
    listed: dict[str, list[Listed]] = {state: [] for state in _HEADINGS}
    for row in rows:
        if row["state"] in listed:
            asked = row["first_asked_at"].isoformat(timespec="minutes")
            listed[row["state"]].append(
                Listed(row["question_id"], row["principal"], row["target_key"], row["args"], asked)
            )
    counts = {row["state"]: row["total"] for row in rows}
    return Report(contract.name, counts, listed, watched=not contract.caps)


def as_text(reports: Sequence[Report]) -> str:
    return "\n".join(line for report in reports for line in [*_lines(report), ""])


def _lines(report: Report) -> list[str]:
    labels = _LABELS if report.watched else {**_LABELS, "blocked": "blocked"}
    total = sum(report.counts.values())
    lines = [f"{report.contract}: {total} {'case' if total == 1 else 'cases'}"]
    lines += [f"{report.counts[s]:>9}  {labels[s]}" for s in labels if s in report.counts]
    for state, heading in _HEADINGS.items():
        found = report.listed[state]
        if not found:
            continue
        lines += ["", f"  {heading}"]
        lines += [
            f"    {q.first_asked_at}  {q.key}  {json.dumps(q.args)}  {q.principal}  {q.question_id}"
            for q in found
        ]
        if report.counts[state] > len(found):
            lines.append(f"    and {report.counts[state] - len(found)} more")
    return lines
