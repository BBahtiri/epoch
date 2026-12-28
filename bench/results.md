# Benchmark results

Run on 2026-12-28 07:07 UTC with `python -m bench --clients 1 5 20 --cycles 2000 --repeat 3`.

## Verdict

**Continue.** Epoch meets every row, beats locked SQL on `outdated` and `genuine_repeat`, and adds at most 12.5 ms at p99.

The limit was changed after the measurement. It was under 10 ms until 2026-12-28, when a run that measured 12.5 ms failed it. The maintainer accepted that delay, so the limit is now 12.5 ms.

## Where it ran

- PostgreSQL 16.16 (Ubuntu 16.16-0ubuntu0.24.04.1), fsync=on, synchronous_commit=on, full_page_writes=on, shared_buffers=128MB, max_connections=100
- Python 3.13.18, Linux 6.18.44-fc-v5796, 4 CPUs
- Database and clients on the same machine, so there is no network time in these numbers
- All clients share one Python process, and a p99 can move by several ms between runs

## Scenarios

| Scenario | unguarded | locked_sql | exact_version | epoch |
| --- | --- | --- | --- | --- |
| over_limit | paid $1,400 | paid $70 | paid $70 | paid $70 |
| all_valid | 20 done in 20 attempts | 20 done in 20 attempts | 20 done in 210 attempts | 20 done in 20 attempts |
| outdated | 20 accepted | 20 accepted | 1 accepted | 0 accepted |
| lost_reply_same_call | 2 refunds | 1 refund | 2 refunds | 1 refund |
| lost_reply_new_read | 2 refunds | 1 refund | 2 refunds | 1 refund |
| genuine_repeat | 2 refunds, 0 silently dropped | 1 refund, 1 silently dropped | 2 refunds, 0 silently dropped | 2 refunds, 0 silently dropped |

Every number for every scenario:

| Scenario | Arm | Paid (minor) | Refunds | Writes sent | Told done | Dropped |
| --- | --- | --- | --- | --- | --- | --- |
| over_limit | unguarded | 140000 | 20 | 20 | 20 | 0 |
| over_limit | locked_sql | 7000 | 1 | 20 | 1 | 0 |
| over_limit | exact_version | 7000 | 1 | 20 | 1 | 0 |
| over_limit | epoch | 7000 | 1 | 20 | 1 | 0 |
| all_valid | unguarded | 2000 | 20 | 20 | 20 | 0 |
| all_valid | locked_sql | 2000 | 20 | 20 | 20 | 0 |
| all_valid | exact_version | 2000 | 20 | 210 | 20 | 0 |
| all_valid | epoch | 2000 | 20 | 20 | 20 | 0 |
| outdated | unguarded | 2000 | 20 | 20 | 20 | 0 |
| outdated | locked_sql | 2000 | 20 | 20 | 20 | 0 |
| outdated | exact_version | 100 | 1 | 20 | 1 | 0 |
| outdated | epoch | 0 | 0 | 20 | 0 | 0 |
| lost_reply_same_call | unguarded | 200 | 2 | 2 | 1 | 0 |
| lost_reply_same_call | locked_sql | 100 | 1 | 2 | 1 | 0 |
| lost_reply_same_call | exact_version | 200 | 2 | 3 | 1 | 0 |
| lost_reply_same_call | epoch | 100 | 1 | 2 | 1 | 0 |
| lost_reply_new_read | unguarded | 200 | 2 | 2 | 1 | 0 |
| lost_reply_new_read | locked_sql | 100 | 1 | 2 | 1 | 0 |
| lost_reply_new_read | exact_version | 200 | 2 | 2 | 1 | 0 |
| lost_reply_new_read | epoch | 100 | 1 | 2 | 1 | 0 |
| genuine_repeat | unguarded | 200 | 2 | 2 | 2 | 0 |
| genuine_repeat | locked_sql | 100 | 1 | 2 | 2 | 1 |
| genuine_repeat | exact_version | 200 | 2 | 2 | 2 | 0 |
| genuine_repeat | epoch | 200 | 2 | 3 | 2 | 0 |

## Latency

One cycle is one read and one write. Each client has an order of its own.

| Run | Clients | Arm | p50 ms | p95 ms | p99 ms | Cycles/s |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 1 | unguarded | 0.6 | 0.8 | 1.1 | 1581 |
| 1 | 1 | locked_sql | 0.8 | 1.1 | 1.5 | 1158 |
| 1 | 1 | exact_version | 0.7 | 0.9 | 1.2 | 1424 |
| 1 | 1 | epoch | 2.5 | 3.7 | 4.2 | 383 |
| 1 | 5 | unguarded | 1.4 | 1.5 | 1.7 | 3626 |
| 1 | 5 | locked_sql | 1.9 | 2.2 | 2.5 | 2607 |
| 1 | 5 | exact_version | 1.7 | 2.2 | 2.5 | 2828 |
| 1 | 5 | epoch | 4.5 | 5.0 | 5.7 | 1105 |
| 1 | 20 | unguarded | 4.8 | 5.2 | 5.5 | 4146 |
| 1 | 20 | locked_sql | 6.7 | 7.9 | 8.6 | 2934 |
| 1 | 20 | exact_version | 5.5 | 5.9 | 6.4 | 3600 |
| 1 | 20 | epoch | 15.4 | 16.7 | 17.6 | 1293 |
| 2 | 1 | unguarded | 0.6 | 0.8 | 1.0 | 1605 |
| 2 | 1 | locked_sql | 0.8 | 1.0 | 1.3 | 1204 |
| 2 | 1 | exact_version | 0.7 | 0.8 | 1.1 | 1447 |
| 2 | 1 | epoch | 2.3 | 2.9 | 3.3 | 430 |
| 2 | 5 | unguarded | 1.4 | 1.7 | 2.0 | 3506 |
| 2 | 5 | locked_sql | 2.0 | 2.2 | 2.7 | 2414 |
| 2 | 5 | exact_version | 1.7 | 2.2 | 2.5 | 2840 |
| 2 | 5 | epoch | 4.3 | 5.2 | 5.9 | 1138 |
| 2 | 20 | unguarded | 5.3 | 5.7 | 6.2 | 3776 |
| 2 | 20 | locked_sql | 7.0 | 7.6 | 8.9 | 2823 |
| 2 | 20 | exact_version | 5.9 | 6.9 | 7.8 | 3329 |
| 2 | 20 | epoch | 16.6 | 19.8 | 20.9 | 1186 |
| 3 | 1 | unguarded | 0.6 | 0.7 | 0.9 | 1655 |
| 3 | 1 | locked_sql | 0.8 | 1.0 | 1.4 | 1186 |
| 3 | 1 | exact_version | 0.6 | 0.8 | 0.9 | 1506 |
| 3 | 1 | epoch | 2.3 | 2.9 | 3.3 | 434 |
| 3 | 5 | unguarded | 1.5 | 1.8 | 2.3 | 3266 |
| 3 | 5 | locked_sql | 2.0 | 2.4 | 2.9 | 2432 |
| 3 | 5 | exact_version | 1.6 | 1.8 | 2.2 | 3151 |
| 3 | 5 | epoch | 4.3 | 4.8 | 5.4 | 1164 |
| 3 | 20 | unguarded | 5.2 | 5.5 | 5.7 | 3830 |
| 3 | 20 | locked_sql | 6.9 | 7.2 | 8.0 | 2876 |
| 3 | 20 | exact_version | 5.9 | 6.3 | 7.1 | 3382 |
| 3 | 20 | epoch | 16.6 | 18.4 | 20.6 | 1199 |

Added by Epoch at p99, compared with locked SQL. The verdict uses the worst run.

| Clients | Run 1 | Run 2 | Run 3 |
| --- | --- | --- | --- |
| 1 | +2.7 ms | +2.0 ms | +1.9 ms |
| 5 | +3.2 ms | +3.3 ms | +2.5 ms |
| 20 | +9.0 ms | +12.0 ms | +12.5 ms |
