# How it works in detail

[Back to the README](../README.md)

- [The four tools](#the-four-tools)
- [The two commands](#the-two-commands)
- [When a no comes back](#when-a-no-comes-back)
- [What is guaranteed](#what-is-guaranteed)
- [What Epoch does not do](#what-epoch-does-not-do)

## The four tools

Each action is described in a YAML contract, for one existing table. The server gives the agent
four tools per contract. For the example contract `refund_reserve` they are:

- `refund_reserve_ask(order_id, amount_minor)` stores the question. It returns the facts, a
  `question_id`, and either `allowed` or every rule that fails.
- `refund_reserve_commit(question_id)` locks the row, checks that the guarded facts are unchanged
  and the rules hold, writes, and records the outcome, all in one transaction. The amount comes
  from the stored question.
- `refund_reserve_close(question_id, reason)` says why nothing was written: `blocked`,
  `customer_withdrew` or `other`. After that, this `question_id` writes nothing any more. It is
  optional: a question that is not written within 30 minutes counts as a no by itself.
- `refund_reserve_reopened()` lends the agent one earlier no whose reason is gone, with current
  facts and a new `question_id`.

A commit replies with one of these:

| Reply | Meaning |
| --- | --- |
| `COMMITTED` | Written |
| `CONFLICT` | Not written, because something changed. `STALE` comes with the current facts and a new `question_id`. `POSSIBLE_DUPLICATE` means that the same request was written a short time ago, and the agent has to confirm |
| `REJECTED` | Not written, because a rule fails |
| `ERROR` | Not written, or the outcome is unknown. The message says which |

Sending the identical call again never writes twice.

## The two commands

- `epoch-gate watch` tests every refusal again once a minute. It reads the tables themselves, so it
  sees a change by any system.
- `epoch-gate report` counts how the questions ended. It lists the ones where the rules allowed the
  write and nobody made it, and the reopened ones that no agent has picked up or answered.

## When a no comes back

1. Every rule in the contract passes on the current row, with the stored amount, for the whole
   settle time.
2. The customer has not withdrawn.
3. Nothing was written through this contract for the same record since the question was asked. If
   the same request was asked again, only the newest question counts.
4. The question has not reopened before. If the new one is blocked again, that one is watched.

Reopening never writes to your tables. The agent is told to ask the customer first, and the commit
tests everything again. If the agent neither writes nor closes a reopened question within 30
minutes, it is offered again. After three times it goes to the report.

The `follow_up` block of the contract sets the three times:

```yaml
follow_up:
  answer_within_minutes: 30   # after that, a question without a write counts as a no
  settle_minutes: 10          # the rules must pass this long before a question reopens
  keep_days: 30               # then the refusal is deleted
```

## What is guaranteed

| Guaranteed for writes through Epoch | Condition |
| --- | --- |
| No limit in the contract is exceeded | For balances: always. For caps: other systems may insert child rows safely, but may not raise existing ones. `check` refuses a cap when row-level security could hide child rows |
| Every guarded fact still equals what the agent was shown | Also when other systems changed it, with or without a version column. A value that changed and changed back counts as equal |
| Sending the identical call again never writes twice | Always. A question with a write is never deleted |
| A question and the ones that replaced it write at most once | Also when two agents hold it at the same time. If someone else writes after a question was reopened, the agent has to confirm first |
| Change, record and outcome are saved together or not at all | They are in the same database |

## What Epoch does not do

- It only knows questions that were asked through it. An agent that already sees the hold in
  another tool may say no without asking. In [our chats](BENCHMARKS.md#does-an-agent-ask-first) the
  model asked anyway, but another model or prompt may not. If you can, leave facts that block an
  action out of your general lookup.
- It only tests the rules in the contract. A no for another reason, such as a doubtful photo, shows
  up in the report as allowed without a write, unless the agent closes the question.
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
- Not covered: agents with direct database access, effects outside the database, and poor decisions
  on current facts.
