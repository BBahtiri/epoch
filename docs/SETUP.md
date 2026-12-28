# Use it on your own database

[Back to the README](../README.md)

You need PostgreSQL 16 or newer and Python 3.12 or newer. Install Epoch with
`pip install epoch-gate`, or put `uvx` in front of the commands below and
[uv](https://docs.astral.sh/uv/) gets it for you. Set `EPOCH_DSN` to the database.

1. [Write a contract](#1-write-a-contract)
2. [Create the epoch schema](#2-create-the-epoch-schema)
3. [Give each role its rights](#3-give-each-role-its-rights)
4. [Check and serve](#4-check-and-serve)
5. [Run the watch](#5-run-the-watch)
6. [Change a contract later](#6-change-a-contract-later)

## 1. Write a contract

Start from one of the two examples. Each line in them is commented.

- [`refund_reserve.yaml`](../examples/shop/contracts/refund_reserve.yaml) is for a table with a
  balance column.
- [`refund_capped.yaml`](../examples/shop/capped/refund_capped.yaml) is for a shop without one: it
  limits the sum of the refunds. Use one or the other for the same money.

Keep in mind:

- Give amounts a `minimum`. Without one, a negative amount passes a limit and adds credit.
- Limits and duplicate checks apply per contract. Two contracts that write the same money need the
  same limits, or together they can exceed them.

## 2. Create the epoch schema

`epoch-gate init` creates the `epoch` schema. Run it once, as a role that may create it. The tables
of version 0.1.0 do not fit: `init` says so and changes nothing.

## 3. Give each role its rights

The agent must not have the connection string. Anything with direct database access can write
around the gate.

The serving role needs these grants, plus what `epoch-gate check` reports for your own tables:

```sql
grant usage on schema epoch to app;
grant select, insert, update on epoch.questions, epoch.operations to app;
```

The watch never writes to your tables, so give it a role of its own. It says at the start what is
missing.

```sql
grant usage on schema epoch, shop to app_watch;
grant select on shop.orders to app_watch;
grant select, update, delete on epoch.questions to app_watch;
grant select, delete on epoch.operations to app_watch;
```

## 4. Check and serve

```sh
epoch-gate check --contracts path/to/contracts
epoch-gate serve --contracts path/to/contracts --principal support-bot
```

- Run `check` with the serving role. It also warns about a fact that is shown, but that neither a
  guard nor a rule checks.
- `--principal` is who the server asks and writes as. Duplicates are detected per principal, and
  only the principal that asked gets a question back.
- If the database does not answer within 10 seconds, the server drops the connection and says that
  the outcome is unknown, or that the question was not answered.

## 5. Run the watch

```sh
epoch-gate watch --contracts path/to/contracts
```

Run one watch per database, as a service that starts again by itself. After a break, the settle
time starts again, because nobody saw what happened in between.

`epoch-gate report --contracts path/to/contracts` shows how the questions ended.

## 6. Change a contract later

You may change a contract while questions are on file. A changed rule applies to the stored refusals
too, so relaxing one can reopen them. A question whose arguments no longer fit is refused with
`QUESTION_OUTDATED`.
