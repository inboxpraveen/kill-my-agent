-- More ways to attack a run: a clone of the worker, a job that is handed out twice, and a payment
-- provider that lies. And what it takes to survive them.

-- What visitors planned for the worker at a checkpoint, and what was done to it.
ALTER TABLE chaos.kill_plans RENAME TO plans;
ALTER TABLE chaos.plans
  ADD COLUMN action text NOT NULL DEFAULT 'kill' CHECK (action IN ('kill', 'clone', 'replay')),
  DROP CONSTRAINT kill_plans_pkey,
  ADD PRIMARY KEY (run_id, point, action);
ALTER TABLE chaos.kills RENAME TO strikes;
-- "dropped" isn't an attack. It is a worker that found out the run is no longer its own.
ALTER TABLE chaos.strikes
  ADD COLUMN action text NOT NULL DEFAULT 'kill' CHECK (action IN ('kill', 'clone', 'replay', 'dropped')),
  ALTER COLUMN point DROP NOT NULL;
GRANT SELECT ON chaos.plans TO kma_api;

-- One lie per call to the provider, in this order.
CREATE TABLE chaos.lies (
  id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id  text NOT NULL,
  lie     text NOT NULL,
  told_at timestamptz
);
CREATE INDEX ON chaos.lies (run_id, id);
GRANT SELECT, INSERT (run_id, lie) ON chaos.lies TO kma_api;
GRANT SELECT, UPDATE (told_at) ON chaos.lies TO kma_chaos;


-- A clone holds the same lease number as the original, so the number alone can't tell them apart. Now
-- every transaction swaps it for the next one. Whoever comes second finds that its number is gone.
DROP FUNCTION core.hold_lease(text, int, float8);
CREATE FUNCTION core.hold_lease(p_run text, p_epoch int, p_seconds float8) RETURNS int
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
  UPDATE core.runs
  SET lease_epoch = lease_epoch + 1,
      lease_expires_at = clock_timestamp() + make_interval(secs => p_seconds)
  WHERE id = p_run AND lease_epoch = p_epoch AND status = 'RUNNING';
  IF NOT FOUND THEN
    RAISE EXCEPTION 'lease % on run % is gone', p_epoch, p_run USING ERRCODE = 'KMA01';
  END IF;
  PERFORM set_config('app.run_id', p_run, true),
          set_config('app.lease_epoch', (p_epoch + 1)::text, true),
          -- A worker that freezes here would keep the run locked, lease or no lease.
          set_config('idle_in_transaction_session_timeout', '5s', true);
  RETURN p_epoch + 1;
END $$;

-- Lets go of the run for a while. A worker that waited itself would be missing for everybody else.
-- Giving a run back isn't a crash, so it doesn't count as an attempt.
CREATE FUNCTION core.put_back(p_seconds float8) RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
  UPDATE core.runs
  SET lease_expires_at = clock_timestamp() + make_interval(secs => p_seconds),
      attempts = attempts - 1
  WHERE id = core.leased_run()
$$;


-- Jobs that were handed out again after they had left the queue.
CREATE TABLE core.redeliveries (
  id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id text NOT NULL REFERENCES core.runs
);
ALTER TABLE core.redeliveries ENABLE ROW LEVEL SECURITY;

-- What a queue does when it thinks that a worker is gone, or loses the note that a job is done.
-- Returns the lease number the job had, or null if no worker had it.
CREATE FUNCTION core.redeliver(p_run text) RETURNS int
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
  number int;
BEGIN
  UPDATE core.runs SET lease_expires_at = '-infinity' WHERE id = p_run AND status = 'RUNNING'
  RETURNING lease_epoch INTO number;
  IF number IS NULL THEN
    INSERT INTO core.redeliveries (run_id) SELECT id FROM core.runs WHERE id = p_run AND status <> 'QUEUED';
  END IF;
  RETURN number;
END $$;

CREATE FUNCTION core.lease_number(p_run text) RETURNS int
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
  SELECT lease_epoch FROM core.runs WHERE id = p_run
$$;

-- Hand such a job to a worker. There is no lease to be had on it, so all that can come of it is a line
-- in the trace. Returns false if there is none.
CREATE FUNCTION core.take_redelivery(p_owner text) RETURNS boolean
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
  WITH job AS (
    DELETE FROM core.redeliveries
    WHERE id = (SELECT id FROM core.redeliveries ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
    RETURNING run_id
  ), noted AS (
    INSERT INTO core.events (run_id, epoch, kind, payload)
    SELECT r.id, r.lease_epoch, 'delivered_again', jsonb_build_object('worker', p_owner, 'status', r.status)
    FROM job JOIN core.runs r ON r.id = job.run_id
    RETURNING 1
  )
  SELECT EXISTS (SELECT FROM noted)
$$;

GRANT CREATE ON SCHEMA core TO kma_definer;
GRANT SELECT, INSERT, UPDATE, DELETE ON core.redeliveries TO kma_definer;  -- UPDATE is for its FOR UPDATE
GRANT INSERT ON core.events TO kma_definer;
ALTER FUNCTION core.hold_lease(text, int, float8) OWNER TO kma_definer;
ALTER FUNCTION core.put_back(float8) OWNER TO kma_definer;
ALTER FUNCTION core.redeliver(text) OWNER TO kma_definer;
ALTER FUNCTION core.lease_number(text) OWNER TO kma_definer;
ALTER FUNCTION core.take_redelivery(text) OWNER TO kma_definer;
REVOKE CREATE ON SCHEMA core FROM kma_definer;
REVOKE EXECUTE ON FUNCTION core.hold_lease(text, int, float8), core.put_back(float8), core.redeliver(text),
  core.lease_number(text), core.take_redelivery(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION core.hold_lease(text, int, float8), core.put_back(float8),
  core.take_redelivery(text) TO kma_worker;
GRANT USAGE ON SCHEMA core TO kma_chaos;
GRANT EXECUTE ON FUNCTION core.redeliver(text), core.lease_number(text) TO kma_chaos;
