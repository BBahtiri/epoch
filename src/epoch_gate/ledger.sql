-- Epoch's own tables. Everything else in the database belongs to the application.
create schema if not exists epoch;

-- One row per ask. A case is a question and the questions that replaced it.
create table if not exists epoch.questions (
  question_id     text primary key,
  case_id         text not null,           -- the first question of the case
  successor       text,                    -- the question that replaced this one
  principal       text not null,
  contract        text not null,
  contract_digest text not null,
  target_key      text not null,
  args            jsonb not null,
  seen            jsonb not null,          -- the facts the agent was shown
  failing         text[] not null,         -- the rules that failed when it was last tested
  offers          integer not null default 0,
  answer_by       timestamptz not null,    -- after this, silence counts as a no
  closed          text check (closed in ('blocked', 'customer_withdrew', 'other')),
  passing_since   timestamptz,             -- set by the watch
  reopened_at     timestamptz,             -- set by the watch
  created_at      timestamptz not null default now()
);

create index if not exists questions_blocked on epoch.questions (contract)
  where successor is null and reopened_at is null and failing <> '{}';

create index if not exists questions_by_record on epoch.questions (contract, target_key, created_at)
  where successor is null;

create table if not exists epoch.operations (
  operation_id text primary key,
  question_id  text not null references epoch.questions,
  case_id      text not null,
  principal    text not null,
  contract     text not null,
  target_key   text not null,
  args         jsonb not null,
  status       text not null check (status in ('PENDING', 'COMMITTED', 'CONFLICT', 'REJECTED')),
  code         text not null,
  result       jsonb not null,
  created_at   timestamptz not null default now()
);

create unique index if not exists operations_one_commit_per_case
  on epoch.operations (case_id) where status = 'COMMITTED';

create index if not exists operations_by_question on epoch.operations (question_id);

create index if not exists operations_recent
  on epoch.operations (contract, target_key, created_at) where status = 'COMMITTED';
