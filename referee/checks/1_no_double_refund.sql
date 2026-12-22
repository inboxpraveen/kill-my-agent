-- One request, one payout. Judged on the provider's books, not the agent's.
SELECT reference AS run_id,
       format('The provider paid this request %s times.', count(*)) AS detail
FROM provider.payouts
GROUP BY reference
HAVING count(*) > 1
