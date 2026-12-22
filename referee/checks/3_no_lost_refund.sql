-- The clock starts when the refund is approved, by policy or by a person.
SELECT r.id AS run_id,
       format('Approved, but still %s after the %s limit.', r.status, r.time_limit) AS detail
FROM core.runs r
JOIN core.refunds f ON f.run_id = r.id
WHERE r.id = ANY ($1)
  AND f.approved_at + r.time_limit <
      CASE WHEN r.status IN ('PAID', 'NEEDS_HUMAN') THEN r.finished_at ELSE clock_timestamp() END

UNION ALL

-- PAID has to mean paid.
SELECT f.run_id, 'The ledger says PAID, but the provider never paid it.'
FROM core.refunds f
WHERE f.run_id = ANY ($1)
  AND f.status = 'PAID'
  AND NOT EXISTS (SELECT FROM provider.payouts p WHERE p.reference = f.run_id)
