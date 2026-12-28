<h1 align="center">Epoch Gate</h1>

<p align="center">
  Your AI agent says no. Epoch remembers the question<br>
  and brings it back when the answer changes.
</p>

<p align="center">
  <a href="https://github.com/BBahtiri/epoch/actions/workflows/ci.yml"><img src="https://github.com/BBahtiri/epoch/actions/workflows/ci.yml/badge.svg?branch=main" alt="Test status"></a>
  <img src="https://img.shields.io/badge/PostgreSQL-16%2B-336791?logo=postgresql&logoColor=white" alt="PostgreSQL 16 or newer">
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12 or newer">
  <a href="https://github.com/BBahtiri/epoch/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-34A853" alt="Apache 2.0 license"></a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/BBahtiri/epoch/main/docs/images/story-dark.png">
    <img src="https://raw.githubusercontent.com/BBahtiri/epoch/main/docs/images/story-light.png" alt="At 10:00 the agent refuses a $70 refund because the order is on hold. At 12:00 the hold is lifted. Without Epoch nothing happens, because nobody wrote down that there was a question. With Epoch, the no comes back to the agent about ten minutes later and the refund is paid." width="100%">
  </picture>
</p>

A customer asks for $70 back. The order is on hold, so the agent says no. Two hours later the hold
is gone, but nobody remembers that there was a question. The customer has to come back and ask
again.

Epoch sits between your AI agent and your PostgreSQL database and does two things:

- **It remembers every no.** A refused request stays on file together with its reason. Epoch tests
  it again every minute and hands it back to the agent once the reason is gone.
- **It makes every yes safe.** Before anything is written, Epoch checks that the facts are still
  what the agent saw and that your rules allow it. The same request is never written twice.

You keep your tables as they are. Epoch is an [MCP](https://modelcontextprotocol.io) server, so it
works with any agent that can use MCP tools.

**Contents:** [How it works](#how-it-works) · [Try it](#try-it) · [Does it work?](#does-it-work) ·
[Good to know](#good-to-know) · [More detail](#more-detail)

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/BBahtiri/epoch/main/docs/images/how-it-works-dark.png">
    <img src="https://raw.githubusercontent.com/BBahtiri/epoch/main/docs/images/how-it-works-light.png" alt="The agent asks. If your rules allow it, Epoch checks again and writes once to your own table. If not, the no stays on file, is tested every minute, and goes back to the agent when its reason is gone." width="100%">
  </picture>
</p>

You describe each action once, in a short file called a contract. It names the table, the facts
that matter and your rules. This is the core of the
[refund example](https://github.com/BBahtiri/epoch/blob/main/examples/shop/contracts/refund_reserve.yaml):

```yaml
name: refund_reserve
target: {table: shop.orders, key: order_id}
guard: [currency, status, hold]        # must not have changed since the question
require:                               # your rules
  - {code: HOLD, column: hold, op: eq, value: false}
  - {code: LIMIT, column: remaining_minor, op: gte, arg: amount_minor}
effect:                                # what a yes writes
  - {column: remaining_minor, op: subtract, arg: amount_minor}
```

The agent then has four tools for this action:

| Tool | What it is for |
| --- | --- |
| `refund_reserve_ask` | Ask whether the refund is allowed. The answer comes with the current facts |
| `refund_reserve_commit` | Carry it out |
| `refund_reserve_close` | Say why it was not carried out, for example because the customer changed their mind |
| `refund_reserve_reopened` | Pick up an earlier no whose reason is gone |

And you have two commands: `epoch-gate watch` tests the refusals every minute, and
`epoch-gate report` shows how the questions ended.

## Try it

You need [uv](https://docs.astral.sh/uv/), which gets Epoch from
[PyPI](https://pypi.org/project/epoch-gate/) and runs it. This plays the story above in a few
seconds, without an agent or a database of your own:

```sh
uvx "epoch-gate[demo]" demo
```

A script plays the agent, and Epoch's replies are real:

```text
1. A customer asks for $70 back. The agent asks Epoch first.
   -> {"allowed": false, "failing": ["HOLD"]}
2. The shop lifts the hold. Nobody tells the agent, so without Epoch it ends here.
3. Epoch tests every no again, and the reason for this one is gone.
4. The agent asks whether there is anything to follow up.
   -> {"found": true, "key": "ord-7", "args": {"amount_minor": 7000}}
5. The customer still wants the money, so the agent pays.
   -> {"status": "COMMITTED"}
```

The demo downloads a small PostgreSQL of about 25 MB, starts it and deletes its data at the end. On
Linux and macOS, run it as a normal user, because PostgreSQL does not run as root.

### Use your own agent

You also need [Docker](https://docs.docker.com/get-started/get-docker/). The clone is only for the
example. This starts a database with one order:

```sh
git clone https://github.com/BBahtiri/epoch && cd epoch
docker compose up -d --wait
docker compose exec -T postgres psql -U postgres < examples/shop/schema.sql
export EPOCH_DSN=postgresql://postgres:postgres@localhost:55432/postgres
uvx epoch-gate init
```

<details>
<summary>On Windows with PowerShell</summary>

Two lines are different:

```powershell
Get-Content examples/shop/schema.sql | docker compose exec -T postgres psql -U postgres
$env:EPOCH_DSN = "postgresql://postgres:postgres@localhost:55432/postgres"
```

</details>

Add Epoch to your agent's MCP settings, with your own path:

```json
{
  "mcpServers": {
    "epoch-gate": {
      "command": "uvx",
      "args": ["epoch-gate", "serve", "--contracts", "/path/to/epoch/examples/shop/contracts",
               "--principal", "support-bot"],
      "env": {"EPOCH_DSN": "postgresql://postgres:postgres@localhost:55432/postgres"}
    }
  }
}
```

Ask your agent to **refund $20 on order `ord-7`**. It asks Epoch and then pays.

### See a no come back

1. In `examples/shop/contracts/refund_reserve.yaml`, set `settle_minutes: 0`. Normally Epoch waits
   until the rules have passed for ten minutes.
2. Put the order on hold:

   ```sh
   docker compose exec -T postgres psql -U postgres -c "update shop.orders set hold = true"
   ```

3. Ask your agent to **refund $70 on order `ord-7`**. The answer is no.
4. Start the watch in a second terminal, with `EPOCH_DSN` set there too:

   ```sh
   uvx epoch-gate watch --contracts examples/shop/contracts --every 5
   ```

5. Lift the hold. Within five seconds the watch prints `refund_reserve: 1 reopened, 0 deleted`.

   ```sh
   docker compose exec -T postgres psql -U postgres -c "update shop.orders set hold = false"
   ```

6. Ask your agent whether there is **anything to follow up**. It gets the $70 back and can pay it.

## Does it work?

| We tried | What happened |
| --- | --- |
| 200 chats in which a real model has to refuse a refund | All 200 questions were on file afterwards, and nothing was paid. In 100 of the chats the model could already see the reason for the no |
| 20 agents refund $70 at the same moment, from an order with $100 | One refund of $70. Without any check, $1,400 was paid |
| The reply gets lost, and the agent sends the same refund again | One refund. Without any check, two |
| 20 agents ask and write at the same time | The slowest 1 in 100 requests take 8 to 9 ms longer than with careful hand-written code |

You could build a good part of this yourself. A carefully written query that looks through the
refusals every night did as well in four of our five follow-up tests. Epoch also tells you when a
request was allowed and nobody acted, it answers within minutes instead of overnight, and a new
action needs a contract instead of new code. All numbers and their weak points are in
[Benchmarks](https://github.com/BBahtiri/epoch/blob/main/docs/BENCHMARKS.md).

## Good to know

- **It only remembers what goes through it.** If the agent says no without asking Epoch, there is
  nothing to bring back.
- **It only knows the rules in the contract.** It cannot judge a doubtful photo or a bad excuse.
- **It never pays by itself.** A no that comes back goes to the agent, which is told to ask the
  customer first. Then everything is checked again.
- **The agent must not have its own database access.** Otherwise it can write around Epoch.
- **It is young.** This is version 0.3.0. Try it on a copy of your data before you rely on it.

## More detail

- [How it works in detail](https://github.com/BBahtiri/epoch/blob/main/docs/HOW-IT-WORKS.md):
  every reply, when a no comes back, what is guaranteed and what is not
- [Use it on your own database](https://github.com/BBahtiri/epoch/blob/main/docs/SETUP.md):
  contracts, database roles, running the watch
- [Benchmarks](https://github.com/BBahtiri/epoch/blob/main/docs/BENCHMARKS.md):
  all results, how they were measured, how to run them

## Development

```sh
docker compose up -d --wait
uv run ruff check . && uv run ruff format --check . && uv run mypy --strict src && uv run pytest
```

Licensed under [Apache 2.0](https://github.com/BBahtiri/epoch/blob/main/LICENSE).
