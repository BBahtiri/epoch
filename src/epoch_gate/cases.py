"""The SQL that names what has become of a question."""

from __future__ import annotations

MAX_OFFERS = 3  # then a person takes over

_WRITTEN = (
    "exists (select 1 from epoch.operations as o "
    "where o.case_id = q.case_id and o.status = 'COMMITTED')"
)
_LATER_WRITE = (
    "exists (select 1 from epoch.operations as o where o.contract = q.contract "
    "and o.target_key = q.target_key and o.status = 'COMMITTED' and o.created_at >= "
    "(select f.created_at from epoch.questions as f where f.question_id = q.case_id))"
)
_ASKED_AGAIN = (
    "exists (select 1 from epoch.questions as n where n.successor is null "
    "and n.contract = q.contract and n.target_key = q.target_key "
    "and n.principal = q.principal and n.args = q.args and n.created_at > q.created_at)"
)
# The agent was told that this may be a repeat, and left it at that.
_ALREADY_DONE = (
    "(select o.code from epoch.operations as o where o.question_id = q.question_id "
    "order by o.created_at desc limit 1) = 'POSSIBLE_DUPLICATE'"
)
_OFFER_AGAIN = f"case when q.offers < {MAX_OFFERS} then 'reopened' else 'given_up' end"

# For a row `q` of epoch.questions whose successor is null. The first match wins.
STATE = f"""case
  when {_WRITTEN} then 'written'
  when q.closed = 'customer_withdrew' then 'withdrawn'
  when {_LATER_WRITE} or {_ASKED_AGAIN} or {_ALREADY_DONE} then 'superseded'
  when q.reopened_at is not null then {_OFFER_AGAIN}
  when q.failing <> '{{}}' then 'blocked'
  when q.closed = 'other' then 'declined'
  when q.closed is null and now() < q.answer_by then
    case when q.offers = 0 then 'open' else 'offered' end
  when q.closed = 'blocked' or q.offers = 0 then 'unexplained'
  else {_OFFER_AGAIN}
end"""
