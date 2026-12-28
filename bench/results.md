# Benchmark results

Run on 2026-12-28 09:28 UTC with `python -m bench --clients 1 5 20 --cycles 2000 --repeat 3`.

## Verdict

**Continue.** Epoch meets every row, beats locked SQL on `outdated` and `genuine_repeat`, shows more than a nightly query, and adds at most 12.5 ms at p99.

The limit was changed after the measurement. It was under 10 ms until 2026-12-28, when a run that measured 12.5 ms failed it. The maintainer accepted that delay, so the limit is now 12.5 ms.

## Where it ran

- PostgreSQL 16.16 (Ubuntu 16.16-0ubuntu0.24.04.1), fsync=on, synchronous_commit=on, full_page_writes=on, shared_buffers=128MB, max_connections=100
- Python 3.13.18, Linux 6.18.44-fc-v5796, 4 CPUs
- Database and clients on the same machine, so there is no network time in these numbers
- All clients share one Python process, and a p99 can move by several ms between runs

## Scenarios

| Scenario | unguarded | locked_sql | conditional_update | exact_version | epoch |
| --- | --- | --- | --- | --- | --- |
| over_limit | paid $1,400 | paid $70 | paid $70 | paid $70 | paid $70 |
| all_valid | 20 done in 20 attempts | 20 done in 20 attempts | 20 done in 20 attempts | 20 done in 210 attempts | 20 done in 20 attempts |
| outdated | 20 accepted | 20 accepted | 0 accepted | 1 accepted | 0 accepted |
| lost_reply_same_call | 2 refunds | 1 refund | 2 refunds | 2 refunds | 1 refund |
| lost_reply_new_read | 2 refunds | 1 refund | 2 refunds | 2 refunds | 1 refund |
| genuine_repeat | 2 refunds, 0 silently dropped | 1 refund, 1 silently dropped | 2 refunds, 0 silently dropped | 2 refunds, 0 silently dropped | 2 refunds, 0 silently dropped |

Every number for every scenario:

| Scenario | Arm | Paid (minor) | Refunds | Writes sent | Told done | Dropped |
| --- | --- | --- | --- | --- | --- | --- |
| over_limit | unguarded | 140000 | 20 | 20 | 20 | 0 |
| over_limit | locked_sql | 7000 | 1 | 20 | 1 | 0 |
| over_limit | conditional_update | 7000 | 1 | 20 | 1 | 0 |
| over_limit | exact_version | 7000 | 1 | 20 | 1 | 0 |
| over_limit | epoch | 7000 | 1 | 20 | 1 | 0 |
| all_valid | unguarded | 2000 | 20 | 20 | 20 | 0 |
| all_valid | locked_sql | 2000 | 20 | 20 | 20 | 0 |
| all_valid | conditional_update | 2000 | 20 | 20 | 20 | 0 |
| all_valid | exact_version | 2000 | 20 | 210 | 20 | 0 |
| all_valid | epoch | 2000 | 20 | 20 | 20 | 0 |
| outdated | unguarded | 2000 | 20 | 20 | 20 | 0 |
| outdated | locked_sql | 2000 | 20 | 20 | 20 | 0 |
| outdated | conditional_update | 0 | 0 | 20 | 0 | 0 |
| outdated | exact_version | 100 | 1 | 20 | 1 | 0 |
| outdated | epoch | 0 | 0 | 20 | 0 | 0 |
| lost_reply_same_call | unguarded | 200 | 2 | 2 | 1 | 0 |
| lost_reply_same_call | locked_sql | 100 | 1 | 2 | 1 | 0 |
| lost_reply_same_call | conditional_update | 200 | 2 | 2 | 1 | 0 |
| lost_reply_same_call | exact_version | 200 | 2 | 3 | 1 | 0 |
| lost_reply_same_call | epoch | 100 | 1 | 2 | 1 | 0 |
| lost_reply_new_read | unguarded | 200 | 2 | 2 | 1 | 0 |
| lost_reply_new_read | locked_sql | 100 | 1 | 2 | 1 | 0 |
| lost_reply_new_read | conditional_update | 200 | 2 | 2 | 1 | 0 |
| lost_reply_new_read | exact_version | 200 | 2 | 2 | 1 | 0 |
| lost_reply_new_read | epoch | 100 | 1 | 2 | 1 | 0 |
| genuine_repeat | unguarded | 200 | 2 | 2 | 2 | 0 |
| genuine_repeat | locked_sql | 100 | 1 | 2 | 2 | 1 |
| genuine_repeat | conditional_update | 200 | 2 | 2 | 2 | 0 |
| genuine_repeat | exact_version | 200 | 2 | 2 | 2 | 0 |
| genuine_repeat | epoch | 200 | 2 | 3 | 2 | 0 |

## Follow-up

What happens after a refusal, compared with a refusal log and a careful query that looks every night for refusals that would pass now. Every scenario has 200 orders.

| Scenario | What happens | nightly_query | epoch |
| --- | --- | --- | --- |
| cleared | All orders are on hold and refused. Then another system frees every fifth. | 40 offered, 0 needless, 0 missed | 40 offered, 0 needless, 0 missed |
| flapping | Refused, freed for five minutes, and on hold again. | 0 offered | 0 offered |
| paid_meanwhile | Refused and freed. Then the customer asks again and is paid. | 0 offered, 1 refund | 0 offered, 1 refund |
| crash | An agent picks the refusal up and stops. Half an hour later another one picks it up and pays. Then the first one wakes up and pays too. | offered again: 1, 1 refund | offered again: 1, 1 refund |
| silent | The rules allow the refund, but the agent never writes it. | 0 listed | 1 listed |

## Latency

One cycle is one read and one write. Each client has an order of its own.

| Run | Clients | Arm | p50 ms | p95 ms | p99 ms | Cycles/s |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 1 | unguarded | 0.6 | 0.7 | 0.8 | 1705 |
| 1 | 1 | locked_sql | 0.8 | 0.9 | 1.1 | 1269 |
| 1 | 1 | conditional_update | 0.6 | 0.7 | 0.9 | 1682 |
| 1 | 1 | exact_version | 0.7 | 0.8 | 0.9 | 1491 |
| 1 | 1 | epoch | 2.2 | 2.6 | 2.9 | 465 |
| 1 | 5 | unguarded | 1.3 | 1.5 | 1.5 | 3713 |
| 1 | 5 | locked_sql | 1.9 | 2.0 | 2.1 | 2689 |
| 1 | 5 | conditional_update | 1.4 | 1.5 | 1.6 | 3677 |
| 1 | 5 | exact_version | 1.6 | 1.7 | 1.9 | 3171 |
| 1 | 5 | epoch | 4.0 | 4.4 | 5.0 | 1257 |
| 1 | 20 | unguarded | 5.0 | 5.2 | 5.4 | 4014 |
| 1 | 20 | locked_sql | 6.8 | 7.0 | 7.1 | 2939 |
| 1 | 20 | conditional_update | 5.0 | 5.2 | 5.3 | 4003 |
| 1 | 20 | exact_version | 5.8 | 6.1 | 6.3 | 3417 |
| 1 | 20 | epoch | 14.5 | 15.2 | 15.7 | 1381 |
| 2 | 1 | unguarded | 0.6 | 0.7 | 0.8 | 1697 |
| 2 | 1 | locked_sql | 0.8 | 0.9 | 1.0 | 1275 |
| 2 | 1 | conditional_update | 0.6 | 0.7 | 0.8 | 1716 |
| 2 | 1 | exact_version | 0.7 | 0.8 | 0.9 | 1483 |
| 2 | 1 | epoch | 2.1 | 2.6 | 3.0 | 476 |
| 2 | 5 | unguarded | 1.4 | 1.5 | 1.6 | 3669 |
| 2 | 5 | locked_sql | 1.9 | 2.0 | 2.2 | 2658 |
| 2 | 5 | conditional_update | 1.4 | 1.5 | 1.7 | 3636 |
| 2 | 5 | exact_version | 1.7 | 1.8 | 2.2 | 2972 |
| 2 | 5 | epoch | 4.1 | 4.3 | 4.5 | 1224 |
| 2 | 20 | unguarded | 4.8 | 5.0 | 5.1 | 4166 |
| 2 | 20 | locked_sql | 6.6 | 6.8 | 7.0 | 3029 |
| 2 | 20 | conditional_update | 4.7 | 4.9 | 5.0 | 4225 |
| 2 | 20 | exact_version | 5.4 | 5.7 | 5.8 | 3666 |
| 2 | 20 | epoch | 13.9 | 14.6 | 15.0 | 1434 |
| 3 | 1 | unguarded | 0.6 | 0.8 | 0.9 | 1628 |
| 3 | 1 | locked_sql | 0.8 | 1.0 | 1.3 | 1208 |
| 3 | 1 | conditional_update | 0.6 | 0.7 | 0.9 | 1662 |
| 3 | 1 | exact_version | 0.6 | 0.8 | 1.0 | 1497 |
| 3 | 1 | epoch | 2.1 | 2.5 | 2.8 | 463 |
| 3 | 5 | unguarded | 1.5 | 1.6 | 1.8 | 3360 |
| 3 | 5 | locked_sql | 2.0 | 2.1 | 2.2 | 2502 |
| 3 | 5 | conditional_update | 1.5 | 1.6 | 1.7 | 3373 |
| 3 | 5 | exact_version | 1.5 | 1.7 | 1.7 | 3225 |
| 3 | 5 | epoch | 3.8 | 4.3 | 4.5 | 1290 |
| 3 | 20 | unguarded | 4.8 | 4.9 | 5.0 | 4215 |
| 3 | 20 | locked_sql | 6.6 | 6.9 | 7.2 | 3035 |
| 3 | 20 | conditional_update | 5.0 | 5.3 | 5.9 | 3982 |
| 3 | 20 | exact_version | 5.8 | 6.1 | 6.2 | 3439 |
| 3 | 20 | epoch | 14.3 | 14.9 | 15.2 | 1400 |

Added by Epoch at p99, compared with locked SQL. The verdict uses the worst run.

| Clients | Run 1 | Run 2 | Run 3 |
| --- | --- | --- | --- |
| 1 | +1.8 ms | +2.0 ms | +1.5 ms |
| 5 | +2.9 ms | +2.4 ms | +2.3 ms |
| 20 | +8.6 ms | +8.0 ms | +8.0 ms |

The version before this one (commit 5c63638), measured with the same command on the same machine one minute later:

| Clients | Run 1 | Run 2 | Run 3 |
| --- | --- | --- | --- |
| 1 | +1.9 ms | +1.7 ms | +1.7 ms |
| 5 | +2.6 ms | +2.9 ms | +2.8 ms |
| 20 | +9.1 ms | +9.0 ms | +13.2 ms |
