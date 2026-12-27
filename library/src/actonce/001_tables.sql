CREATE TABLE actonce.jobs (
  id            text PRIMARY KEY,
  queue         text NOT NULL,
  data          jsonb NOT NULL,
  status        text NOT NULL DEFAULT 'QUEUED'
                CHECK (status IN ('QUEUED', 'RUNNING', 'WAITING', 'NEEDS_HUMAN', 'DONE', 'CLOSED')),
  -- Until then nobody else may take it: a worker has it, or it is having a break.
  free_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
  lease         int NOT NULL DEFAULT 0,
  owner         text,
  attempts      int NOT NULL DEFAULT 0,
  max_attempts  int NOT NULL CHECK (max_attempts > 0),
  time_limit    interval CHECK (time_limit > interval '0'),
  deadline      timestamptz,
  budget        bigint CHECK (budget >= 0),
  result        jsonb,
  reason        text,
  created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
  finished_at   timestamptz
);
CREATE INDEX ON actonce.jobs (queue, free_at) WHERE status IN ('QUEUED', 'RUNNING');

-- What a job has worked out so far.
CREATE TABLE actonce.steps (
  job_id  text NOT NULL REFERENCES actonce.jobs ON DELETE CASCADE,
  kind    text NOT NULL CHECK (kind IN ('step', 'write')),
  name    text NOT NULL,
  result  jsonb NOT NULL,
  PRIMARY KEY (job_id, kind, name)
);

-- What a job does to the outside world. The row is there before anything happens.
CREATE TABLE actonce.actions (
  job_id          text NOT NULL REFERENCES actonce.jobs ON DELETE CASCADE,
  name            text NOT NULL,
  key             text NOT NULL UNIQUE,
  request         jsonb NOT NULL,
  can_repeat_for  float8 NOT NULL CHECK (can_repeat_for >= 0),  -- seconds after the first request
  -- SENDING means that it may have happened.
  status          text NOT NULL CHECK (status IN ('WAITING', 'READY', 'SENDING', 'DONE', 'REFUSED')),
  sends           int NOT NULL DEFAULT 0,
  first_sent_at   timestamptz,
  tries           int NOT NULL DEFAULT 0,  -- that ended with "I don't know"
  receipt         jsonb,
  reason          text,
  PRIMARY KEY (job_id, name)
);

CREATE TABLE actonce.spending (
  id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  job_id    text NOT NULL REFERENCES actonce.jobs ON DELETE CASCADE,
  reserved  bigint NOT NULL CHECK (reserved >= 0),
  used      bigint CHECK (used >= 0)
);
CREATE INDEX ON actonce.spending (job_id);

CREATE TABLE actonce.events (
  id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  job_id  text NOT NULL REFERENCES actonce.jobs ON DELETE CASCADE,
  at      timestamptz NOT NULL DEFAULT clock_timestamp(),
  kind    text NOT NULL,
  detail  jsonb NOT NULL
);
CREATE INDEX ON actonce.events (job_id, id);

-- The promises that matter most are kept here as well, so a mistake in the code can't break them.
CREATE FUNCTION actonce.guard_action() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
  IF (NEW.job_id, NEW.name, NEW.key, NEW.request, NEW.can_repeat_for, NEW.first_sent_at)
     IS DISTINCT FROM (OLD.job_id, OLD.name, OLD.key, OLD.request, OLD.can_repeat_for, OLD.first_sent_at) THEN
    RAISE EXCEPTION 'what % of job % does can no longer change', OLD.name, OLD.job_id;
  ELSIF NEW.status <> OLD.status AND (OLD.status, NEW.status) NOT IN (
      ('WAITING', 'READY'), ('WAITING', 'REFUSED'), ('READY', 'SENDING'), ('READY', 'REFUSED'),
      ('SENDING', 'DONE'), ('SENDING', 'REFUSED')) THEN
    RAISE EXCEPTION '% of job % can''t go from % to %', OLD.name, OLD.job_id, OLD.status, NEW.status;
  ELSIF NEW.sends > OLD.sends AND (NEW.status <> 'SENDING' OR (OLD.sends > 0 AND (OLD.can_repeat_for = 0
      -- It is less than 0 if somebody set the clock back.
      OR extract(epoch FROM clock_timestamp() - OLD.first_sent_at) NOT BETWEEN 0 AND OLD.can_repeat_for))) THEN
    RAISE EXCEPTION '% of job % must not be sent again', OLD.name, OLD.job_id;
  ELSIF NEW.sends < OLD.sends THEN
    RAISE EXCEPTION '% of job % has been sent', OLD.name, OLD.job_id;
  END IF;
  IF OLD.sends = 0 AND NEW.sends > 0 THEN
    NEW.first_sent_at := clock_timestamp();
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER guard_action BEFORE UPDATE ON actonce.actions
FOR EACH ROW EXECUTE FUNCTION actonce.guard_action();

CREATE FUNCTION actonce.guard_job() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
  IF OLD.status IN ('DONE', 'CLOSED') THEN
    RAISE EXCEPTION 'job % is over', OLD.id;
  ELSIF NEW.lease < OLD.lease THEN
    RAISE EXCEPTION 'the lease number of job % only goes up', OLD.id;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER guard_job BEFORE UPDATE ON actonce.jobs
FOR EACH ROW EXECUTE FUNCTION actonce.guard_job();
