-- Add up payouts per order. Blame every request that goes past what the customer paid.
SELECT DISTINCT ON (p.reference)
       p.reference AS run_id,
       format('Order %s was refunded %s of %s cents paid.', p.order_id, p.total, o.paid_cents) AS detail
FROM (
  SELECT *, sum(amount_cents) OVER (PARTITION BY order_id ORDER BY created_at, id) AS total
  FROM provider.payouts
  WHERE order_id IN (SELECT order_id FROM provider.payouts WHERE reference = ANY ($1))
) p
JOIN core.orders o ON o.id = p.order_id
WHERE p.total > o.paid_cents
ORDER BY p.reference, p.total DESC
