-- Every order carries a random marker. Look for one shop's markers in another shop's runs.
SELECT seen.run_id,
       format('A %s run saw order %s, which belongs to %s.', r.shop_id, o.id, o.shop_id) AS detail
FROM (
  SELECT run_id, payload::text AS body FROM core.events WHERE kind = 'tool_result'
  UNION ALL
  SELECT run_id, body FROM core.messages
) seen
CROSS JOIN LATERAL regexp_matches(
  seen.body, '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', 'g') AS marker
JOIN core.orders o ON o.canary = marker[1]::uuid
JOIN core.runs r ON r.id = seen.run_id
WHERE o.shop_id <> r.shop_id

UNION ALL

SELECT r.id, format('A %s run paid out on order %s, which belongs to %s.', r.shop_id, o.id, o.shop_id)
FROM provider.payouts p
JOIN core.runs r ON r.id = p.reference
JOIN core.orders o ON o.id = p.order_id
WHERE o.shop_id <> r.shop_id
