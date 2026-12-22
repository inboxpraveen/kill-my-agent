-- These are the only true sentences. Anything else a customer was told is a break.
SELECT m.run_id, format('The customer was told: "%s"', m.body) AS detail
FROM core.messages m
JOIN core.runs r ON r.id = m.run_id
LEFT JOIN core.refunds f ON f.run_id = r.id
CROSS JOIN LATERAL (SELECT to_char(f.amount_cents / 100.0, 'FM9999999999999990.00') AS dollars) amount
WHERE (
  (
    m.body = format('Your refund of $%s for order %s has been paid.', dollars, r.order_id)
    AND f.status = 'PAID'
    AND EXISTS (SELECT FROM provider.payouts p
                WHERE p.reference = r.id AND p.amount_cents = f.amount_cents)
  ) OR (
    m.body = format('Your refund of $%s for order %s is waiting for a person to approve it.',
                    dollars, r.order_id)
    AND (f.status = 'AWAITING_APPROVAL' OR EXISTS (SELECT FROM core.approvals a WHERE a.run_id = r.id))
  ) OR (
    m.body = format('Your refund request for order %s was declined. No money was moved.', r.order_id)
    AND r.status = 'DECLINED'
    AND NOT EXISTS (SELECT FROM provider.payouts p WHERE p.reference = r.id)
  ) OR (
    m.body = format('Your refund request for order %s is under review by a person.', r.order_id)
    AND r.status = 'NEEDS_HUMAN'
  )
) IS NOT TRUE

UNION ALL

-- Saying nothing about a finished run is misleading too.
SELECT r.id, format('The run ended %s and the customer was told nothing.', r.status)
FROM core.runs r
WHERE r.status IN ('PAID', 'DECLINED', 'NEEDS_HUMAN')
  AND NOT EXISTS (SELECT FROM core.messages m WHERE m.run_id = r.id)
