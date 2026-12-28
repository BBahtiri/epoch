"""The follow-up scenarios, for Epoch and for a hand-written refusal log with a nightly query."""

import pytest

from bench.followup import FOLLOW_UP_ARMS, FollowUpResult, run_follow_up
from bench.verdict import follow_up_verdict

EXPECTED = {  # scenario -> offered, needless, missed, refunds, listed
    ("epoch", "cleared"): (40, 0, 0, 0, 0),
    ("epoch", "flapping"): (0, 0, 0, 0, 0),
    ("epoch", "paid_meanwhile"): (0, 0, 0, 1, 0),
    ("epoch", "crash"): (1, 0, 0, 1, 0),
    ("epoch", "silent"): (0, 0, 0, 0, 1),
    ("nightly_query", "cleared"): (40, 0, 0, 0, 0),
    ("nightly_query", "flapping"): (0, 0, 0, 0, 0),
    ("nightly_query", "paid_meanwhile"): (0, 0, 0, 1, 0),
    ("nightly_query", "crash"): (1, 0, 0, 1, 0),
    ("nightly_query", "silent"): (0, 0, 0, 0, 0),
}


@pytest.mark.parametrize("case", EXPECTED)
async def test_follow_up(pool, case):
    arm, scenario = case
    result = await run_follow_up(scenario, FOLLOW_UP_ARMS[arm], pool)
    assert result == FollowUpResult(*EXPECTED[case])


def test_the_verdict_on_follow_up():
    good = {case: FollowUpResult(*numbers) for case, numbers in EXPECTED.items()}
    assert follow_up_verdict(good) == []
    paid_twice = {**good, ("epoch", "crash"): FollowUpResult(1, 0, 0, 2, 0)}
    assert follow_up_verdict(paid_twice) == ["fails crash: refunds is 2, needs 1"]
    tie = {**good, ("nightly_query", "silent"): good["epoch", "silent"]}
    assert follow_up_verdict(tie) == [
        "does no better than a nightly query on paid_meanwhile, crash and silent"
    ]
