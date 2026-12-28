-- Epoch's own tables. Everything else in the database belongs to the application.
create schema if not exists epoch;

create table if not exists epoch.receipts (
  receipt_id      text primary key,
  principal       text not null,
  contract        text not null,
  contract_digest text not null,
  target_key      text not null,
  seen            jsonb not null,
  created_at      timestamptz not null default now()
);

create table if not exists epoch.operations (
  operation_id text primary key,
  receipt_id   text not null references epoch.receipts,
  principal    text not null,
  contract     text not null,
  target_key   text not null,
  args         jsonb not null,
  status       text not null check (status in ('PENDING', 'COMMITTED', 'CONFLICT', 'REJECTED')),
  code         text not null,
  result       jsonb not null,
  created_at   timestamptz not null default now()
);

create unique index if not exists operations_one_commit_per_receipt
  on epoch.operations (receipt_id) where status = 'COMMITTED';

create index if not exists operations_recent
  on epoch.operations (principal, contract, target_key, created_at) where status = 'COMMITTED';
