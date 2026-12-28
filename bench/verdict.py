"""The rule for continuing. Every reason returned is a reason to stop."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict

from .followup import FollowUpResult
from .latency import Latency
from .scenarios import ScenarioResult

# Under 10 until 2026-12-28, when the maintainer accepted the 12.5 ms that had been measured.
LIMIT_MS = 12.5
# What Epoch must show in each scenario.
REQUIRED = {
    "over_limit": {"paid_minor": 7000},
    "all_valid": {"attempts": 20, "accepted": 20},
    "outdated": {"accepted": 0},
    "lost_reply_same_call": {"refunds": 1},
    "lost_reply_new_read": {"refunds": 1},
    "genuine_repeat": {"refunds": 2},
}
# The same for what happens after a refusal.
REQUIRED_FOLLOW_UP = {
    "cleared": FollowUpResult(offered=40, needless=0, missed=0, refunds=0, listed=0),
    "flapping": FollowUpResult(offered=0, needless=0, missed=0, refunds=0, listed=0),
    "paid_meanwhile": FollowUpResult(offered=0, needless=0, missed=0, refunds=1, listed=0),
    "crash": FollowUpResult(offered=1, needless=0, missed=0, refunds=1, listed=0),
    "silent": FollowUpResult(offered=0, needless=0, missed=0, refunds=0, listed=1),
}
_HARD = ("paid_meanwhile", "crash", "silent")


def verdict(
    scenarios: Mapping[tuple[str, str], ScenarioResult],
    latencies: Mapping[tuple[str, int], Latency],
) -> list[str]:
    reasons = []
    for name, wanted in REQUIRED.items():
        result = scenarios["epoch", name]
        for field, value in wanted.items():
            got = getattr(result, field)
            if got != value:
                reasons.append(f"fails {name}: {field} is {got}, needs {value}")
    ours, theirs = scenarios["epoch", "outdated"], scenarios["locked_sql", "outdated"]
    if not ours.accepted < theirs.accepted:
        reasons.append("does not beat locked SQL on outdated")
    ours, theirs = scenarios["epoch", "genuine_repeat"], scenarios["locked_sql", "genuine_repeat"]
    if not ours.silently_dropped < theirs.silently_dropped:
        reasons.append("does not beat locked SQL on genuine_repeat")
    for clients in sorted({clients for _, clients in latencies}):
        added = latencies["epoch", clients].p99_ms - latencies["locked_sql", clients].p99_ms
        if round(added, 1) > LIMIT_MS:  # judged as reported, to a tenth
            noun = "client" if clients == 1 else "clients"
            reasons.append(
                f"adds {added:.1f} ms at p99 with {clients} {noun} (limit: {LIMIT_MS} ms)"
            )
    return reasons


def follow_up_verdict(results: Mapping[tuple[str, str], FollowUpResult]) -> list[str]:
    reasons = []
    for name, wanted in REQUIRED_FOLLOW_UP.items():
        got = asdict(results["epoch", name])
        for field, value in asdict(wanted).items():
            if got[field] != value:
                reasons.append(f"fails {name}: {field} is {got[field]}, needs {value}")
    if all(results["nightly_query", name] == REQUIRED_FOLLOW_UP[name] for name in _HARD):
        reasons.append("does no better than a nightly query on paid_meanwhile, crash and silent")
    return reasons
