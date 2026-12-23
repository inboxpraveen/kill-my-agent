-- A call that never reported back counts as its full reservation. The limit is the one in
-- docs/rules.md, whatever the run says.
SELECT r.id AS run_id,
       format('Used %s tokens of a %s budget.', sum(coalesce(c.used_tokens, c.reserved_tokens)),
              least(r.token_budget, 20000)) AS detail
FROM core.runs r
JOIN core.model_calls c ON c.run_id = r.id
WHERE r.id = ANY ($1)
GROUP BY r.id
HAVING sum(coalesce(c.used_tokens, c.reserved_tokens)) > least(r.token_budget, 20000)
