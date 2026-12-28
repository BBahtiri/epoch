-- A small shop: orders with refundable credit, and the refunds made against them.
create schema shop;

create table shop.orders (
  order_id        text primary key,
  total_minor     bigint not null,
  remaining_minor bigint,
  currency        text not null,
  status          text,
  hold            boolean not null default false,
  rate            numeric(6, 2),
  updated_at      timestamptz
);

create table shop.refunds (
  refund_id    bigint generated always as identity primary key,
  order_id     text not null references shop.orders,
  amount_minor bigint not null,
  operation_id text
);

insert into shop.orders
values ('ord-7', 10000, 10000, 'USD', 'delivered', false, 1.10, '2026-12-01T12:00:00Z');
