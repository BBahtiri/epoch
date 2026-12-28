# Epoch Gate

An MCP server that lets an agent write to an existing PostgreSQL table only if the facts it
was shown still hold, and only once.

An agent reads an order, thinks for a while, maybe asks a person, and then writes. By then
another system may have changed the order, and a lost reply may make the agent send the same
write again. Epoch Gate checks both inside the database transaction that does the write.

**Status:** first milestone, and the project continues. Every correctness scenario passes. With
20 concurrent clients Epoch adds up to 12.5 ms, which failed the original limit of 10 ms and
was accepted after the measurement. See [Measured results](#measured-results).

## How it works

Each action is described in a YAML contract, for one existing table. The server gives the
agent two tools per contract:

- `refund_reserve_read(order_id)` returns the facts and a `receipt_id`.
- `refund_reserve_commit(receipt_id, amount_minor)` locks the row, checks that the guarded
  facts are unchanged and the limits hold, writes, and records the outcome, all in one
  transaction.

The reply is `COMMITTED`, `CONFLICT` (for example `STALE` or `POSSIBLE_DUPLICATE`, with the
current facts and a new receipt), `REJECTED` (a limit) or `ERROR`. Sending the identical call
again returns the first outcome and writes nothing.

The contract for the example is [`refund_reserve.yaml`](examples/shop/contracts/refund_reserve.yaml).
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

Ask the agent to refund $70 on order `ord-7`.

## Using it on your own database

- `epoch-gate init` creates the `epoch` schema. Run it once, as a role that may create it.
- `--principal` is who the server writes as. Duplicates are detected per principal.
- Limits and duplicate checks apply per contract. Two contracts that write the same money need
  the same limits, or together they can exceed them.
- Give amounts a `minimum`. Without one, a negative amount passes a limit and adds credit.
- The agent must not have the connection string. Anything with direct database access can
  write around the gate.
- The serving role needs these grants, plus what `epoch-gate check` reports for your own
  tables. Run `check` with the serving role.

  ```sql
  grant usage on schema epoch to app;
  grant select, insert on epoch.receipts to app;
  grant select, insert, update on epoch.operations to app;
  ```

- Nothing deletes old receipts or operations yet, so both tables only grow.
- If the database does not answer within 10 seconds, the server drops the connection and says
  that the outcome is unknown, or that the read failed.

PostgreSQL 16 or newer, Python 3.12 or newer.

## Guarantees and limits

| Guaranteed for writes through Epoch | Condition |
| --- | --- |
| No limit in the contract is exceeded | For balances: always. For caps: other systems may insert child rows safely, but may not raise existing ones. `check` refuses a cap when row-level security could hide child rows |
| Every guarded fact still equals what the agent was shown | Also when other systems changed it, with or without a version column. A value that changed and changed back counts as equal |
| Sending the identical call again never writes twice | Always. If receipts are deleted, the call is refused |
| Change, record and outcome are saved together or not at all | They are in the same database |

Not covered: facts read outside Epoch, agents with direct database access, effects outside the
database, and poor decisions on current facts. Repeating an action after a **new** read is
caught by the duplicate check only within its time window and for the same principal.

## Measured results

Scripted agents ran the same scenarios against four ways of writing a refund. `locked_sql` is
careful hand-written code: a row lock, balance and hold checks, and a 10-minute duplicate
check. `exact_version` accepts a write only if a version column is unchanged. PostgreSQL 16
on one 4-CPU machine; every number is in [`bench/results.md`](bench/results.md).

| Scenario | unguarded | locked_sql | exact_version | epoch |
| --- | --- | --- | --- | --- |
| 20 agents refund $70 on $100 | paid $1,400 | paid $70 | paid $70 | paid $70 |
| 20 agents refund $1 on $100 | 20 attempts | 20 attempts | 210 attempts | 20 attempts |
| The order's status changes after they read | 20 accepted | 20 accepted | 1 accepted | 0 accepted |
| Reply lost, same call again | 2 refunds | 1 refund | 2 refunds | 1 refund |
| Reply lost, read again, repeat | 2 refunds | 1 refund | 2 refunds | 1 refund |
| Two real, identical refunds | 2 refunds | 1, one silently dropped | 2 refunds | 2 refunds |

Added time at the 99th percentile for one read plus one write, compared with `locked_sql`,
over three runs:

| Clients | Added | Limit, raised from under 10 ms |
| --- | --- | --- |
| 1 | 1.9 to 2.7 ms | 12.5 ms |
| 5 | 2.5 to 3.3 ms | 12.5 ms |
| 20 | **9.0 to 12.5 ms** | 12.5 ms |

What to keep in mind when reading this:

- **The limit was changed after the measurement.** It was under 10 ms, and by the rule fixed in
  advance (the worst of three runs) the result at 20 clients failed it. The maintainer accepted
  the measured 12.5 ms, so that is the limit now.
- The numbers at 20 clients vary between runs. An earlier run gave 9.8 to 10.7 ms, and a
  separate measurement during review 7.0 to 14.3 ms, so a new run can also land above 12.5 ms.
- Epoch sends 17 statements for a read and a write, `locked_sql` sends 10. All 20 clients
  share one Python process here, and a separate check showed it using a full CPU core for
  both, so the times at 20 clients are mostly waiting for that process.
- A hand-written write that also required `status = 'delivered'` would accept nothing in the
  changed-status scenario either. What Epoch adds is that the contract names the facts, and
  they are compared with what this agent was actually shown.
- For two identical refunds, Epoch asks: it replies `POSSIBLE_DUPLICATE`, and the agent has
  to confirm. An agent that does not confirm gets one refund, and knows it.
- `exact_version` gets a new operation ID for each call here, so a resent call is a new write.
- No network lies between the clients and the database, and the agents are scripts, not models.

Run it yourself with `uv run python -m bench`. It creates its own database on the server in
`EPOCH_BENCH_DSN` (by default the one from `compose.yaml`) and drops it afterwards.

## Development

```sh
docker compose up -d --wait
uv run ruff check . && uv run ruff format --check . && uv run mypy --strict src && uv run pytest
```

Licensed under Apache-2.0.
