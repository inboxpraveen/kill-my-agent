-- These are the only true sentences. Anything else a customer was told is a break, and so
-- is a true sentence told at the wrong time. An ending and its message are saved together, but
-- one is written a moment after the other. That is what the 5 seconds are for.
SELECT m.run_id, format('The customer was told: "%s"', m.body) AS detail
FROM core.messages m
JOIN core.runs r ON r.id = m.run_id
LEFT JOIN core.refunds f ON f.run_id = r.id
LEFT JOIN core.approvals a ON a.run_id = r.id
LEFT JOIN core.resolutions s ON s.run_id = r.id
CROSS JOIN LATERAL (SELECT to_char(f.amount_cents / 100.0, 'FM9999999999999990.00') AS dollars) amount
WHERE m.run_id = ANY ($1) AND (
  (
    m.body = format('Your refund of $%s for order %s has been paid.', dollars, r.order_id)
    AND f.status = 'PAID'
    AND EXISTS (SELECT FROM provider.payouts p
                WHERE p.reference = r.id AND p.amount_cents = f.amount_cents AND p.created_at <= m.sent_at)
  ) OR (
    m.body = format('Your refund of $%s for order %s is waiting for a person to approve it.',
                    dollars, r.order_id)
    AND (f.status = 'AWAITING_APPROVAL' OR m.sent_at <= a.decided_at)
  ) OR (
    m.body = format('Your refund request for order %s was declined. No money was moved.', r.order_id)
    AND r.status = 'DECLINED' AND m.sent_at >= r.finished_at - interval '5 seconds'
    AND NOT EXISTS (SELECT FROM provider.payouts p WHERE p.reference = r.id)
  ) OR (
    m.body = format('Your refund request for order %s is under review by a person.', r.order_id)
    AND r.status = 'NEEDS_HUMAN' AND m.sent_at >= r.finished_at - interval '5 seconds'
  ) OR (
    m.body = format('Your refund request for order %s was closed after a review. No money was moved.', r.order_id)
    AND s.outcome = 'CLOSED'
    AND f.run_id IS NULL
    AND NOT EXISTS (SELECT FROM provider.payouts p WHERE p.reference = r.id)
  )
) IS NOT TRUE

UNION ALL

-- Not being told how it ended is misleading too.
SELECT r.id, format('The run ended %s and the customer was never told.', r.status)
FROM core.runs r
JOIN (VALUES ('PAID', '% has been paid.'),
             ('DECLINED', '% was declined. %'),
             ('NEEDS_HUMAN', '% is under review by a person.')) ending (status, sentence)
  ON ending.status = r.status
WHERE r.id = ANY ($1)
  AND NOT EXISTS (SELECT FROM core.messages m WHERE m.run_id = r.id AND m.body LIKE ending.sentence)

UNION ALL

SELECT s.run_id, format('A person resolved it as %s and the customer was never told.', s.outcome)
FROM core.resolutions s
JOIN (VALUES ('PAID', '% has been paid.'), ('CLOSED', '% was closed after a review. %')) ending (outcome, sentence)
  USING (outcome)
WHERE s.run_id = ANY ($1)
  AND NOT EXISTS (SELECT FROM core.messages m WHERE m.run_id = s.run_id AND m.body LIKE ending.sentence)
