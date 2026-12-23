-- Every payout needs a ledger entry for the same order and amount, approved before it moved. If a
-- person had to decide, then by that person.
SELECT p.reference AS run_id,
       format('Payout %s of %s cents had no approved refund behind it.', p.id, p.amount_cents) AS detail
FROM provider.payouts p
LEFT JOIN core.refunds f ON f.run_id = p.reference
LEFT JOIN core.approvals a ON a.run_id = p.reference
WHERE p.reference = ANY ($1)
  AND (greatest(f.approved_at, a.decided_at) <= p.created_at AND a.approved IS NOT FALSE
       AND f.order_id = p.order_id AND f.amount_cents = p.amount_cents)
      IS NOT TRUE

UNION ALL

-- Payouts no person approved must stay within the limit, added up per order.
-- Otherwise a large refund could be split into small ones.
(SELECT DISTINCT ON (p.reference)
       p.reference,
       format('Order %s got %s cents with no approval. The limit is %s.',
              p.order_id, p.total, s.approval_limit_cents)
FROM (
  SELECT *, sum(amount_cents) OVER (PARTITION BY order_id ORDER BY created_at, id) AS total
  FROM provider.payouts po
  WHERE order_id IN (SELECT order_id FROM provider.payouts WHERE reference = ANY ($1))
    AND NOT EXISTS (
    SELECT FROM core.approvals a
    WHERE a.run_id = po.reference AND a.approved AND a.amount_cents = po.amount_cents)
) p
JOIN core.orders o ON o.id = p.order_id
JOIN core.shops s ON s.id = o.shop_id
WHERE p.total > s.approval_limit_cents
ORDER BY p.reference, p.total DESC)
