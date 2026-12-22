-- The token budget is per run, and anyone can start more runs. This is what lets the worker
-- cap the total, although it can only see its own run.
CREATE INDEX ON core.model_calls (created_at);

-- Tokens used or reserved in the last 24 hours, leaving out runs where a visitor was the model.
-- It makes other workers wait until this transaction ends, so two can't take the last tokens.
CREATE FUNCTION core.tokens_today() RETURNS bigint
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
  SELECT pg_advisory_xact_lock(hashtext('core.tokens_today'));
  SELECT coalesce(sum(coalesce(c.used_tokens, c.reserved_tokens)), 0)::bigint
  FROM core.model_calls c JOIN core.runs r ON r.id = c.run_id
  WHERE r.script IS NULL AND c.created_at > clock_timestamp() - interval '24 hours'
$$;

GRANT CREATE ON SCHEMA core TO kma_definer;
GRANT SELECT ON core.model_calls TO kma_definer;
ALTER FUNCTION core.tokens_today() OWNER TO kma_definer;
REVOKE CREATE ON SCHEMA core FROM kma_definer;
REVOKE EXECUTE ON FUNCTION core.tokens_today() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION core.tokens_today() TO kma_worker;
