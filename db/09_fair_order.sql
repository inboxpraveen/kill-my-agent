-- As in 02_core.sql, except that a run which keeps losing its worker moves back in the queue, 20
-- seconds each time. Otherwise a few people who kill everything make everybody else wait. The first
-- loss is free, because killing a worker once is what most visitors come for. Refunds still go by
-- deadline.
CREATE OR REPLACE FUNCTION core.claim_run(p_owner text, p_seconds float8, p_refunds_only boolean)
RETURNS TABLE (run_id text, epoch int, attempt int, exhausted boolean)
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
  WITH next AS (
    SELECT r.id FROM core.runs r
    LEFT JOIN core.refunds f ON f.run_id = r.id
    WHERE (r.status = 'QUEUED' OR (r.status = 'RUNNING' AND r.lease_expires_at < clock_timestamp()))
      AND (f.run_id IS NOT NULL OR NOT p_refunds_only)
    ORDER BY f.approved_at + r.time_limit NULLS LAST,
             r.created_at + greatest(r.attempts - 1, 0) * interval '20 seconds'
    LIMIT 1
    FOR UPDATE OF r SKIP LOCKED
  )
  UPDATE core.runs r
  SET status = 'RUNNING',
      lease_epoch = r.lease_epoch + 1,
      lease_owner = p_owner,
      lease_expires_at = clock_timestamp() + make_interval(secs => p_seconds),
      attempts = r.attempts + 1
  FROM next
  WHERE r.id = next.id
  RETURNING r.id, r.lease_epoch, r.attempts,
    r.attempts > r.max_attempts OR core.short_of_time(r.id)
$$;
