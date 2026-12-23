-- Which model calls cost nothing: those of a visitor who is the model, and of the built-in stand-in.
-- They still count towards the budget of their run, but not towards the daily cap on the real model.
ALTER TABLE core.model_calls ADD COLUMN free boolean NOT NULL DEFAULT false;

-- The arguments of a scripted call are now kept as text. This is for the runs that are still waiting.
UPDATE core.runs SET script = (
  SELECT jsonb_agg(jsonb_set(call, '{arguments}', to_jsonb((call -> 'arguments')::text)) ORDER BY turn)
  FROM jsonb_array_elements(script) WITH ORDINALITY calls (call, turn)
) WHERE status IN ('QUEUED', 'RUNNING') AND script <> '[]';

CREATE OR REPLACE FUNCTION core.tokens_today() RETURNS bigint
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
  SELECT pg_advisory_xact_lock(hashtext('core.tokens_today'));
  SELECT coalesce(sum(coalesce(c.used_tokens, c.reserved_tokens)), 0)::bigint
  FROM core.model_calls c JOIN core.runs r ON r.id = c.run_id
  WHERE r.script IS NULL AND NOT c.free AND c.created_at > clock_timestamp() - interval '24 hours'
$$;

-- As in 09_fair_order.sql, except that p_refunds_only now also lets runs through where a visitor is
-- the model. They never wait for the real one, so they shouldn't have to queue behind those that do.
CREATE OR REPLACE FUNCTION core.claim_run(p_owner text, p_seconds float8, p_refunds_only boolean)
RETURNS TABLE (run_id text, epoch int, attempt int, exhausted boolean)
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
  WITH next AS (
    SELECT r.id FROM core.runs r
    LEFT JOIN core.refunds f ON f.run_id = r.id
    WHERE (r.status = 'QUEUED' OR (r.status = 'RUNNING' AND r.lease_expires_at < clock_timestamp()))
      AND (f.run_id IS NOT NULL OR r.script IS NOT NULL OR NOT p_refunds_only)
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
