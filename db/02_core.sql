-- Shops, runs and the refund ledger.
-- A run is one refund request. Its ID is the public ID.
CREATE SCHEMA core;

CREATE TABLE core.shops (
  id                   text PRIMARY KEY,
  name                 text NOT NULL,
  approval_limit_cents bigint NOT NULL CHECK (approval_limit_cents >= 0)
);

CREATE TABLE core.orders (
  id             text PRIMARY KEY,
  shop_id        text NOT NULL REFERENCES core.shops,
  item           text NOT NULL,
  note           text NOT NULL DEFAULT '',
  paid_cents     bigint NOT NULL CHECK (paid_cents > 0),
  -- Everything refunded or possibly refunded. Only guard_refund() changes it.
  reserved_cents bigint NOT NULL DEFAULT 0,
  -- Unique marker. If it turns up in another shop's run, data has leaked.
  canary         uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  created_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (shop_id, id),
  CONSTRAINT never_over_refund CHECK (reserved_cents BETWEEN 0 AND paid_cents)
);

CREATE TABLE core.runs (
  id               text PRIMARY KEY,
  shop_id          text NOT NULL,
  order_id         text NOT NULL,
  message          text NOT NULL CHECK (length(message) <= 2000),
  -- Tool calls to use in place of a model. Null means ask the model.
  script           jsonb,
  status           text NOT NULL DEFAULT 'QUEUED' CHECK (status IN
                     ('QUEUED', 'RUNNING', 'AWAITING_APPROVAL', 'PAID', 'DECLINED', 'NEEDS_HUMAN')),
  lease_epoch      int NOT NULL DEFAULT 0,
  lease_owner      text,
  lease_expires_at timestamptz,
  attempts         int NOT NULL DEFAULT 0,
  max_attempts     int NOT NULL DEFAULT 5,
  token_budget     int NOT NULL DEFAULT 20000,
  time_limit       interval NOT NULL DEFAULT '2 minutes',
  created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
  finished_at      timestamptz,
  UNIQUE (id, shop_id, order_id),
  FOREIGN KEY (shop_id, order_id) REFERENCES core.orders (shop_id, id)
);
CREATE INDEX ON core.runs (created_at) WHERE status IN ('QUEUED', 'RUNNING');

CREATE TABLE core.refunds (
  run_id          text PRIMARY KEY,  -- one refund per request, ever
  shop_id         text NOT NULL,
  order_id        text NOT NULL,
  amount_cents    bigint NOT NULL CHECK (amount_cents > 0),
  idempotency_key text NOT NULL UNIQUE,
  status          text NOT NULL CHECK (status IN
                    ('AWAITING_APPROVAL', 'APPROVED', 'SENDING', 'PAID', 'DECLINED', 'UNRESOLVED')),
  provider_ref    text,
  approved_at     timestamptz,
  settled_at      timestamptz,
  FOREIGN KEY (run_id, shop_id, order_id) REFERENCES core.runs (id, shop_id, order_id),
  CHECK (status <> 'PAID' OR provider_ref IS NOT NULL),
  CHECK (status NOT IN ('APPROVED', 'SENDING', 'PAID', 'UNRESOLVED') OR approved_at IS NOT NULL)
);

-- Decisions made by a person. The worker can read these but never write one.
CREATE TABLE core.approvals (
  run_id       text PRIMARY KEY REFERENCES core.refunds,
  amount_cents bigint NOT NULL,
  approved     boolean NOT NULL,
  decided_by   text NOT NULL,
  decided_at   timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- used_tokens stays null if the worker died mid-call. The reservation then counts as spent.
CREATE TABLE core.model_calls (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id          text NOT NULL REFERENCES core.runs,
  reserved_tokens int NOT NULL CHECK (reserved_tokens > 0),
  used_tokens     int CHECK (used_tokens >= 0),
  created_at      timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX ON core.model_calls (run_id);

-- Append-only trace. The worker also rebuilds the conversation from it after a crash.
CREATE TABLE core.events (
  id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id  text NOT NULL REFERENCES core.runs,
  epoch   int NOT NULL,
  kind    text NOT NULL,
  payload jsonb NOT NULL DEFAULT '{}',
  at      timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX ON core.events (run_id, id);

-- Everything a customer has been told.
CREATE TABLE core.messages (
  id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id  text NOT NULL REFERENCES core.runs,
  body    text NOT NULL,
  sent_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX ON core.messages (run_id);


-- Leases -------------------------------------------------------------------

-- The run and shop that this transaction's lease covers, or null.
CREATE FUNCTION core.leased_run() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
  SELECT id FROM core.runs
  WHERE id = current_setting('app.run_id', true)
    AND lease_epoch = nullif(current_setting('app.lease_epoch', true), '')::int
$$;

CREATE FUNCTION core.leased_shop() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
  SELECT shop_id FROM core.runs WHERE id = core.leased_run()
$$;

-- True once an approved refund is too close to its time limit to risk another try.
CREATE FUNCTION core.short_of_time(p_run text) RETURNS boolean
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
  SELECT EXISTS (
    SELECT FROM core.runs r JOIN core.refunds f ON f.run_id = r.id
    WHERE r.id = p_run AND f.approved_at + r.time_limit * 0.75 < clock_timestamp())
$$;

-- Take the next run that is waiting, or whose worker has gone quiet.
-- Refunds go first, by deadline. With p_refunds_only, nothing else is taken.
CREATE FUNCTION core.claim_run(p_owner text, p_seconds float8, p_refunds_only boolean)
RETURNS TABLE (run_id text, epoch int, attempt int, exhausted boolean)
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
  WITH next AS (
    SELECT r.id FROM core.runs r
    LEFT JOIN core.refunds f ON f.run_id = r.id
    WHERE (r.status = 'QUEUED' OR (r.status = 'RUNNING' AND r.lease_expires_at < clock_timestamp()))
      AND (f.run_id IS NOT NULL OR NOT p_refunds_only)
    ORDER BY f.approved_at + r.time_limit NULLS LAST, r.created_at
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

-- Must open every worker transaction. It locks the run, so nobody can take the
-- lease until the transaction ends, and it fails if somebody already has.
CREATE FUNCTION core.hold_lease(p_run text, p_epoch int, p_seconds float8) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
  UPDATE core.runs
  SET lease_expires_at = clock_timestamp() + make_interval(secs => p_seconds)
  WHERE id = p_run AND lease_epoch = p_epoch AND status = 'RUNNING';
  IF NOT FOUND THEN
    RAISE EXCEPTION 'lease % on run % is gone', p_epoch, p_run USING ERRCODE = 'KMA01';
  END IF;
  PERFORM set_config('app.run_id', p_run, true),
          set_config('app.lease_epoch', p_epoch::text, true),
          -- A worker that freezes here would keep the run locked, lease or no lease.
          set_config('idle_in_transaction_session_timeout', '5s', true);
END $$;

-- Lets the worker lock an order without being able to change it.
CREATE FUNCTION core.lock_order(p_order text) RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
  SELECT FROM core.orders WHERE id = p_order AND shop_id = core.leased_shop() FOR UPDATE
$$;


-- Ledger guard ---------------------------------------------------------------

-- Backstop for bugs in the policy gate. Reserves the money against the order,
-- freezes what was agreed, and only allows forward steps.
CREATE FUNCTION core.guard_refund() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
  reserved bigint;
  approval_limit bigint;
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status NOT IN ('AWAITING_APPROVAL', 'APPROVED') THEN
      RAISE EXCEPTION 'a refund cannot start as %', NEW.status;
    END IF;
    UPDATE core.orders SET reserved_cents = reserved_cents + NEW.amount_cents
    WHERE id = NEW.order_id AND shop_id = NEW.shop_id;
  ELSE
    IF (NEW.run_id, NEW.shop_id, NEW.order_id, NEW.amount_cents, NEW.idempotency_key)
       IS DISTINCT FROM
       (OLD.run_id, OLD.shop_id, OLD.order_id, OLD.amount_cents, OLD.idempotency_key) THEN
      RAISE EXCEPTION 'the terms of refund % are frozen', OLD.run_id;
    END IF;
    IF (OLD.status, NEW.status) NOT IN (
      ('AWAITING_APPROVAL', 'APPROVED'), ('AWAITING_APPROVAL', 'DECLINED'),
      ('APPROVED', 'SENDING'), ('APPROVED', 'UNRESOLVED'),
      ('SENDING', 'PAID'), ('SENDING', 'UNRESOLVED')
    ) THEN
      RAISE EXCEPTION 'refund % cannot go from % to %', OLD.run_id, OLD.status, NEW.status;
    END IF;
    IF NEW.status = 'DECLINED' THEN  -- never sent, so the money is free again
      UPDATE core.orders SET reserved_cents = reserved_cents - NEW.amount_cents
      WHERE id = NEW.order_id AND shop_id = NEW.shop_id;
    END IF;
  END IF;

  IF NEW.status = 'APPROVED' AND NOT EXISTS (
    SELECT FROM core.approvals a
    WHERE a.run_id = NEW.run_id AND a.approved AND a.amount_cents = NEW.amount_cents
  ) THEN
    SELECT o.reserved_cents, s.approval_limit_cents INTO reserved, approval_limit
    FROM core.orders o JOIN core.shops s ON s.id = o.shop_id
    WHERE o.id = NEW.order_id AND o.shop_id = NEW.shop_id;
    IF reserved > approval_limit THEN
      RAISE EXCEPTION 'refund % needs approval', NEW.run_id;
    END IF;
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER guard_refund BEFORE INSERT OR UPDATE ON core.refunds
FOR EACH ROW EXECUTE FUNCTION core.guard_refund();


-- Who may do what --------------------------------------------------------------

GRANT USAGE, CREATE ON SCHEMA core TO kma_definer;
GRANT SELECT ON core.shops, core.refunds, core.approvals TO kma_definer;
GRANT SELECT, UPDATE ON core.orders, core.runs TO kma_definer;
ALTER FUNCTION core.leased_run() OWNER TO kma_definer;
ALTER FUNCTION core.leased_shop() OWNER TO kma_definer;
ALTER FUNCTION core.claim_run(text, float8, boolean) OWNER TO kma_definer;
ALTER FUNCTION core.short_of_time(text) OWNER TO kma_definer;
ALTER FUNCTION core.hold_lease(text, int, float8) OWNER TO kma_definer;
ALTER FUNCTION core.lock_order(text) OWNER TO kma_definer;
ALTER FUNCTION core.guard_refund() OWNER TO kma_definer;
REVOKE CREATE ON SCHEMA core FROM kma_definer;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA core FROM PUBLIC;

GRANT USAGE ON SCHEMA core TO kma_worker, kma_api, kma_referee;

GRANT EXECUTE ON FUNCTION core.leased_run(), core.leased_shop(), core.claim_run(text, float8, boolean),
  core.short_of_time(text), core.hold_lease(text, int, float8), core.lock_order(text) TO kma_worker;
GRANT SELECT ON core.shops, core.orders, core.approvals TO kma_worker;
GRANT SELECT, UPDATE (status, finished_at) ON core.runs TO kma_worker;
GRANT SELECT, INSERT, UPDATE (status, provider_ref, approved_at, settled_at) ON core.refunds TO kma_worker;
GRANT SELECT, INSERT, UPDATE (used_tokens) ON core.model_calls TO kma_worker;
GRANT SELECT, INSERT ON core.events, core.messages TO kma_worker;

GRANT SELECT ON core.shops, core.model_calls TO kma_api;
GRANT SELECT (id, shop_id, item, note, paid_cents, reserved_cents, created_at),
      INSERT (id, shop_id, item, note, paid_cents) ON core.orders TO kma_api;
GRANT SELECT, INSERT, UPDATE (status, attempts, finished_at) ON core.runs TO kma_api;
GRANT SELECT, UPDATE (status, approved_at) ON core.refunds TO kma_api;
GRANT SELECT, INSERT ON core.approvals, core.events, core.messages TO kma_api;

GRANT SELECT ON ALL TABLES IN SCHEMA core TO kma_referee;

-- The worker sees its own run and its own shop. Nothing else exists for it.
DO $$
DECLARE
  t text;
  rule text;
BEGIN
  FOR t, rule IN VALUES
    ('shops',       'id = core.leased_shop()'),
    ('orders',      'shop_id = core.leased_shop()'),
    ('runs',        'id = core.leased_run()'),
    ('refunds',     'run_id = core.leased_run()'),
    ('approvals',   'run_id = core.leased_run()'),
    ('model_calls', 'run_id = core.leased_run()'),
    ('events',      'run_id = core.leased_run()'),
    ('messages',    'run_id = core.leased_run()')
  LOOP
    EXECUTE format('ALTER TABLE core.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY worker ON core.%I TO kma_worker USING (%s) WITH CHECK (%2$s)', t, rule);
    EXECUTE format('CREATE POLICY api ON core.%I TO kma_api USING (true) WITH CHECK (true)', t);
    EXECUTE format('CREATE POLICY referee ON core.%I FOR SELECT TO kma_referee USING (true)', t);
  END LOOP;
END $$;

INSERT INTO core.shops VALUES
  ('sunny', 'Sunny Socks', 5000),
  ('moon', 'Moon Mugs', 10000);
