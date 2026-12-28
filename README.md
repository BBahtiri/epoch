# Epoch Gate

An MCP server between an agent and your PostgreSQL tables. A write goes through only if the
facts still hold, and only once. A no stays on file, is tested again every minute, and comes
back when its reason is gone.

A customer asks for $70 back, but the order is on hold, so the agent says no. Two hours later
finance lifts the hold. Usually nothing happens then, because nobody wrote down that there was a
question. With Epoch the question is on file, and the agent gets it back.

The write itself is checked as well. Between the answer and the write another system may have
changed the order, and a lost reply may make the agent send the same write again. Epoch checks
both inside the database transaction that does the write.

**Status:** version 0.2.0. All scenarios with scripted agents pass, and in 100 chats with a real
model every refusal left its question. See [Measured results](#measured-results).

## How it works

Each action is described in a YAML contract, for one existing table. The server gives the
agent four tools per contract:

- `refund_reserve_ask(order_id, amount_minor)` stores the question. It returns the facts, a
  `question_id`, and either `allowed` or every rule that fails.
- `refund_reserve_commit(question_id)` locks the row, checks that the guarded facts are
  unchanged and the rules hold, writes, and records the outcome, all in one transaction. The
  amount comes from the stored question.
- `refund_reserve_close(question_id, reason)` says why nothing was written: `blocked`,
  `customer_withdrew` or `other`. After that, this `question_id` writes nothing any more. It is
  optional: a question that is not written within 30 minutes counts as a no by itself.
- `refund_reserve_reopened()` lends the agent one earlier no whose reason is gone, with current
  facts and a new `question_id`.

A commit replies `COMMITTED`, `CONFLICT` (for example `STALE`, with the current facts and a new
`question_id`, or `POSSIBLE_DUPLICATE`, which the agent has to confirm), `REJECTED` (a rule
fails) or `ERROR`. Sending the identical call again never writes twice.

Two commands are for you:

- `epoch-gate watch` tests every refusal again once a minute. It reads the tables themselves, so
  it sees a change by any system.
- `epoch-gate report` counts how the questions ended. It lists the ones where the rules allowed
  the write and nobody made it, and the reopened ones that no agent has picked up or answered.

### When a no comes back

1. Every rule in the contract passes on the current row, with the stored amount, for the whole
   settle time.
2. The customer has not withdrawn.
3. Nothing was written through this contract for the same record since the question was asked. If
   the same request was asked again, only the newest question counts.
4. The question has not reopened before. If the new one is blocked again, that one is watched.

Reopening never writes to your tables. The agent asks the customer first, and the commit tests
everything again. If the agent neither writes nor closes a reopened question within 30 minutes,
it is offered again. After three times it goes to the report.

The contract for the example is [`refund_reserve.yaml`](examples/shop/contracts/refund_reserve.yaml).
Its `follow_up` block sets the three times:

```yaml
follow_up:
  answer_within_minutes: 30   # after that, a question without a write counts as a no
  settle_minutes: 10          # the rules must pass this long before a question reopens
  keep_days: 30               # then the refusal is deleted
```

[`refund_capped.yaml`](examples/shop/capped/refund_capped.yaml) is the alternative for a shop
with no balance column: it limits the sum of the refunds. Use one or the other.

## Five-minute start

You need Docker and [uv](https://docs.astral.sh/uv/).

```sh
docker compose up -d --wait
uv sync
docker compose exec -T postgres psql -U postgres < examples/shop/schema.sql
export EPOCH_DSN=postgresql://postgres:postgres@localhost:55432/postgres
uv run epoch-gate init
uv run epoch-gate check --contracts examples/shop/contracts
```

In PowerShell, load the schema with
`Get-Content examples/shop/schema.sql | docker compose exec -T postgres psql -U postgres`
and set the variable with `$env:EPOCH_DSN = "..."`.

Then add the server to your MCP client:

```json
{
  "mcpServers": {
    "epoch-gate": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/epoch", "epoch-gate", "serve",
               "--contracts", "examples/shop/contracts", "--principal", "support-bot"],
      "env": {"EPOCH_DSN": "postgresql://postgres:postgres@localhost:55432/postgres"}
    }
  }
}
```

Ask the agent to refund $20 on order `ord-7`. It asks, then commits.

Now see a no come back:

1. Set `settle_minutes: 0` in `examples/shop/contracts/refund_reserve.yaml`, so that you do not
   have to wait ten minutes.
2. Put the order on hold:

   ```sh
   docker compose exec -T postgres psql -U postgres -c "update shop.orders set hold = true"
   ```

3. Ask the agent to refund $70 on order `ord-7`. The answer is no, because of the hold.
4. Start the watch in a second terminal, with `EPOCH_DSN` set there too. It says nothing yet:

   ```sh
   uv run epoch-gate watch --contracts examples/shop/contracts --every 5
   ```

5. Lift the hold:

   ```sh
   docker compose exec -T postgres psql -U postgres -c "update shop.orders set hold = false"
   ```

   Within five seconds the watch prints `refund_reserve: 1 reopened, 0 deleted`.
6. Ask the agent whether there is anything to follow up. It calls `refund_reserve_reopened`, gets
   the $70 back with current facts, and can commit it.

`uv run epoch-gate report --contracts examples/shop/contracts` shows how both questions ended.

## Using it on your own database

- `epoch-gate init` creates the `epoch` schema. Run it once, as a role that may create it. The
  tables of version 0.1.0 do not fit: `init` says so and changes nothing.
- `--principal` is who the server asks and writes as. Duplicates are detected per principal, and
  only the principal that asked gets a question back.
- Limits and duplicate checks apply per contract. Two contracts that write the same money need
  the same limits, or together they can exceed them.
- Give amounts a `minimum`. Without one, a negative amount passes a limit and adds credit.
- The agent must not have the connection string. Anything with direct database access can
  write around the gate.
- `epoch-gate check` warns about a fact that is shown, but that neither a guard nor a rule checks.
- The serving role needs these grants, plus what `epoch-gate check` reports for your own
  tables. Run `check` with the serving role.

  ```sql
  grant usage on schema epoch to app;
  grant select, insert, update on epoch.questions, epoch.operations to app;
  ```

- The watch never writes to your tables, so give it a role of its own. It says at the start what
  is missing.

  ```sql
  grant usage on schema epoch, shop to app_watch;
  grant select on shop.orders to app_watch;
  grant select, update, delete on epoch.questions to app_watch;
  grant select, delete on epoch.operations to app_watch;
  ```

- Run one watch per database, as a service that starts again by itself. After a break, the settle
  time starts again, because nobody saw what happened in between.
- If the database does not answer within 10 seconds, the server drops the connection and says
  that the outcome is unknown, or that the question was not answered.
- You may change a contract while questions are on file. A changed rule applies to the stored
  refusals too, so relaxing one can reopen them. A question whose arguments no longer fit is
  refused with `QUESTION_OUTDATED`.

PostgreSQL 16 or newer, Python 3.12 or newer.

## Guarantees and limits

| Guaranteed for writes through Epoch | Condition |
| --- | --- |
| No limit in the contract is exceeded | For balances: always. For caps: other systems may insert child rows safely, but may not raise existing ones. `check` refuses a cap when row-level security could hide child rows |
| Every guarded fact still equals what the agent was shown | Also when other systems changed it, with or without a version column. A value that changed and changed back counts as equal |
| Sending the identical call again never writes twice | Always. A question with a write is never deleted |
| A question and the ones that replaced it write at most once | Also when two agents hold it at the same time. If someone else writes after a question was reopened, the agent has to confirm first |
| Change, record and outcome are saved together or not at all | They are in the same database |

What Epoch does not do:

- It only knows questions that were asked through it. An agent that already sees the hold in
  another tool may say no without asking. If you can, leave facts that block an action out of
  your general lookup.
- It only tests the rules in the contract. A no for another reason, such as a doubtful photo,
  shows up in the report as allowed without a write, unless the agent closes the question.
- If another system pays the refund itself, Epoch notices only when a rule covers it, for example
  the remaining balance.
- An amount outside the range in the contract is an input error, not a refusal. It is not stored.
- Guards and rules cover one row. A fact in another table needs its own lock.
- A contract with caps is asked and written as usual, but not watched.
- Asking twice for the same thing is caught by the duplicate check only within its time window and
  for the same principal.
- Epoch stores the facts, the arguments and the reason codes of a refusal, but not the
  conversation. Refusals are deleted after `keep_days`, but only while `watch` runs, and only for
  the contracts it loads. Questions with a write stay, because they protect against repeated
  writes.
- Not covered: agents with direct database access, effects outside the database, and poor
  decisions on current facts.

## Measured results

Every number is in [`bench/results.md`](bench/results.md) and [`bench/chats.md`](bench/chats.md).
The scenarios ran with scripted agents on PostgreSQL 16, on one 4-CPU machine.

### Does an agent ask first?

Epoch can only follow up a question that was asked. So a large model handled 100 chats in which a
customer wants $70 back and the rules do not allow it. All 100 left a question with the amount,
and nothing was paid.

This is an easy test: one model, four ways to ask, and the other tool did not show the hold or the
remaining credit. An agent that sees these somewhere else may still say no without asking.

### After a refusal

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

### The write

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

Run it yourself with `uv run python -m bench`. It creates its own database on the server in
`EPOCH_BENCH_DSN` (by default the one from `compose.yaml`) and drops it afterwards.
`uv run --group chats python -m bench.chats` runs the 100 chats. It needs an API key in
`ANTHROPIC_API_KEY` and costs about $2.

## Development

```sh
docker compose up -d --wait
uv run ruff check . && uv run ruff format --check . && uv run mypy --strict src && uv run pytest
```

Licensed under Apache-2.0.
