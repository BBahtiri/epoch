import pytest

from bench.arms import ARMS
from bench.latency import Latency, measure
from bench.scenarios import ScenarioResult, run_scenario
from bench.verdict import verdict

EXPECTED = {  # arm, scenario -> field, value
    ("epoch", "over_limit"): ("paid_minor", 7000),
    ("epoch", "all_valid"): ("attempts", 20),
    ("epoch", "outdated"): ("accepted", 0),
    ("epoch", "lost_reply_same_call"): ("refunds", 1),
    ("epoch", "lost_reply_new_read"): ("refunds", 1),
    ("epoch", "genuine_repeat"): ("refunds", 2),
    ("unguarded", "over_limit"): ("paid_minor", 140000),  # proves the scenario can fail
    ("locked_sql", "outdated"): ("accepted", 20),
    ("locked_sql", "genuine_repeat"): ("silently_dropped", 1),
    ("locked_sql", "lost_reply_same_call"): ("refunds", 1),  # the baseline does dedupe
    ("locked_sql", "over_limit"): ("paid_minor", 7000),
    ("exact_version", "all_valid"): ("attempts", 210),
    ("conditional_update", "outdated"): ("accepted", 0),  # the hardest ordinary competitor
    ("conditional_update", "over_limit"): ("paid_minor", 7000),
    ("conditional_update", "lost_reply_same_call"): ("refunds", 2),
}


@pytest.mark.parametrize("case", EXPECTED)
async def test_scenarios(pool, case):
    arm, scenario = case
    field, value = EXPECTED[case]
    assert getattr(await run_scenario(scenario, ARMS[arm], pool), field) == value


@pytest.mark.parametrize("name", ARMS)
async def test_every_timed_cycle_really_writes(pool, name):
    # A cycle answered from a duplicate check would be fast and would prove nothing.
    result = await measure(ARMS[name], pool, clients=4, cycles=40, warmup=8)
    assert await pool.fetchval("select count(*) from shop.refunds") == 48
    assert 0 < result.p50_ms <= result.p95_ms <= result.p99_ms


def _result(paid=0, refunds=0, attempts=0, accepted=0, dropped=0):
    return ScenarioResult(paid, refunds, attempts, accepted, dropped)


GOOD = {
    ("epoch", "over_limit"): _result(paid=7000),
    ("epoch", "all_valid"): _result(attempts=20, accepted=20),
    ("epoch", "outdated"): _result(accepted=0),
    ("epoch", "lost_reply_same_call"): _result(refunds=1),
    ("epoch", "lost_reply_new_read"): _result(refunds=1),
    ("epoch", "genuine_repeat"): _result(refunds=2),
    ("locked_sql", "outdated"): _result(accepted=20),
    ("locked_sql", "genuine_repeat"): _result(refunds=1, dropped=1),
}


def _latencies(added_p99_ms):
    times = {}
    for clients in (1, 5, 20):
        added = added_p99_ms if clients == 20 else 3.0
        times["locked_sql", clients] = Latency(1.0, 1.5, 2.0, 100.0)
        times["epoch", clients] = Latency(1.0, 1.5, 2.0 + added, 100.0)
    return times


def test_verdict_names_the_reason_to_stop():
    assert verdict(GOOD, _latencies(3.0)) == []
    assert verdict(GOOD, _latencies(12.5)) == []
    assert verdict(GOOD, _latencies(12.6)) == [
        "adds 12.6 ms at p99 with 20 clients (limit: 12.5 ms)"
    ]


def test_verdict_stops_on_a_failed_row_or_no_win():
    failed = {**GOOD, ("epoch", "over_limit"): _result(paid=14000)}
    assert verdict(failed, _latencies(3.0)) == ["fails over_limit: paid_minor is 14000, needs 7000"]
    tie = {**GOOD, ("locked_sql", "outdated"): _result(accepted=0)}
    assert verdict(tie, _latencies(3.0)) == ["does not beat locked SQL on outdated"]
