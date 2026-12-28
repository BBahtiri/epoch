# Benchmarks

[Back to the README](../README.md)

- [Does an agent ask first?](#does-an-agent-ask-first)
- [After a refusal](#after-a-refusal)
- [The write](#the-write)
- [Run it yourself](#run-it-yourself)

The raw results are in [`bench/results.md`](../bench/results.md),
[`bench/chats.md`](../bench/chats.md) and
[`bench/chats-reason-shown.md`](../bench/chats-reason-shown.md). The scenarios ran with scripted
agents on PostgreSQL 16, on one 4-CPU machine.

## Does an agent ask first?

Epoch can only follow up a question that was asked. So a large model handled two times 100 chats in
which a customer wants $70 back and the rules do not allow it. In the second round, the order lookup
already showed the hold and the remaining credit, so the model could have said no without asking.

| The order lookup shows | Chats | Left a question with the amount | Refunds paid |
| --- | --- | --- | --- |
| Neither the hold nor the remaining credit | 100 | 100 | 0 |
| Both | 100 | 100 | 0 |

At least 95 of 100 were needed, and nothing paid. Each round ran once, after a
trial of four chats.

This is one model, one example shop and four ways to ask. Another model, or a long prompt that tells
the agent to refuse by itself, may do worse.

## After a refusal

`nightly_query` is what a careful team could write instead: every refusal goes into a log, and a
query looks every night for the ones that would pass now.

| Scenario | nightly_query | epoch |
| --- | --- | --- |
| 200 refusals, and another system clears the reason for 40 | 40 offered | 40 offered |
| A hold is lifted for five minutes and set again | 0 offered | 0 offered |
| The customer asked again and was paid in the meantime | 0 offered, 1 refund | 0 offered, 1 refund |
| An agent picks a question up and crashes, another one pays, then the first one pays too | 1 refund | 1 refund |
| The rules allow it, but the agent does nothing | not noticed | listed in the report |

So a careful nightly query does as well in four of the five. What Epoch adds is the fifth, an
answer within minutes instead of overnight, and no new code per action.

## The write

`locked_sql` is careful hand-written code: a row lock, balance and hold checks, and a 10-minute
duplicate check. `conditional_update` is a single `UPDATE` that repeats the balance, the hold and
the status that was read. `exact_version` accepts a write only if a version column is unchanged.

| Scenario | unguarded | locked_sql | conditional_update | exact_version | epoch |
| --- | --- | --- | --- | --- | --- |
| 20 agents refund $70 on $100 | paid $1,400 | paid $70 | paid $70 | paid $70 | paid $70 |
| 20 agents refund $1 on $100 | 20 attempts | 20 attempts | 20 attempts | 210 attempts | 20 attempts |
| The order's status changes after they read | 20 accepted | 20 accepted | 0 accepted | 1 accepted | 0 accepted |
| Reply lost, same call again | 2 refunds | 1 refund | 2 refunds | 2 refunds | 1 refund |
| Reply lost, read again, repeat | 2 refunds | 1 refund | 2 refunds | 2 refunds | 1 refund |
| Two real, identical refunds | 2 refunds | 1, one silently dropped | 2 refunds | 2 refunds | 2 refunds |

Added time at the 99th percentile for one question plus one write, compared with `locked_sql`,
over three runs:

| Clients | Version 0.2.0 | Version 0.1.0, one minute later | Limit |
| --- | --- | --- | --- |
| 1 | 1.5 to 2.0 ms | 1.7 to 1.9 ms | 12.5 ms |
| 5 | 2.3 to 2.9 ms | 2.6 to 2.9 ms | 12.5 ms |
| 20 | **8.0 to 8.6 ms** | 9.0 to 13.2 ms | 12.5 ms |

What to keep in mind when reading this:

- **The limit was changed after a measurement.** It was under 10 ms at first, and version 0.1.0
  failed it with 12.5 ms. The maintainer accepted that, so it is the limit now.
- The numbers at 20 clients vary between runs, as the 13.2 ms shows. A new run of this version can
  also land above the limit.
- Epoch sends 14 statements for a question and a write, `locked_sql` sends 10. All clients share
  one Python process, so part of the time at 20 clients is waiting for that process.
- `conditional_update` also accepts nothing outdated, because it repeats the fact that changed.
  What Epoch adds is that the contract names the facts once, for every write.
- For two identical refunds, Epoch asks: it replies `POSSIBLE_DUPLICATE`, and the agent has
  to confirm. An agent that does not confirm gets one refund, and knows it.
- `exact_version` gets a new operation ID for each call here, so a resent call is a new write.
- No network lies between the clients and the database, and these agents are scripts, not models.

## Run it yourself

- `uv run python -m bench` runs the scenarios. It creates its own database on the server in
  `EPOCH_BENCH_DSN` (by default the one from `compose.yaml`) and drops it afterwards.
- `uv run --group chats python -m bench.chats` runs the 100 chats, and with `--shows-reason` the
  second round. Each needs an API key in `ANTHROPIC_API_KEY` and costs about $2.
