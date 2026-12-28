"""The rule for continuing. Every reason returned is a reason to stop."""

from __future__ import annotations

from collections.abc import Mapping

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
