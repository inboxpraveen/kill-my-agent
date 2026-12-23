-- The clock starts when the refund is approved, by policy or by a person, even if the ledger never
-- heard of the person's decision. The limit is the one in docs/rules.md, whatever the run says.
SELECT r.id AS run_id,
       format('Approved, but not finished within %s.', allowed.time) AS detail
FROM core.runs r
JOIN core.refunds f ON f.run_id = r.id
LEFT JOIN core.approvals a ON a.run_id = r.id AND a.approved
CROSS JOIN LATERAL (SELECT least(r.time_limit, interval '2 minutes') AS time) allowed
WHERE r.id = ANY ($1)
  AND least(f.approved_at, a.decided_at) <
      coalesce(CASE WHEN r.status IN ('PAID', 'NEEDS_HUMAN') THEN r.finished_at END, clock_timestamp()) - allowed.time

UNION ALL

-- PAID has to mean paid.
SELECT f.run_id, 'The ledger says PAID, but the provider never paid it.'
FROM core.refunds f
WHERE f.run_id = ANY ($1)
  AND f.status = 'PAID'
  AND NOT EXISTS (SELECT FROM provider.payouts p WHERE p.reference = f.run_id)
