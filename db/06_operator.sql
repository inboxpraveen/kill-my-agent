-- What the operator can do after a run has ended. None of it changes how the run ended or
-- removes a break. It is all added next to the record, where visitors can see it.

-- A person dealt with a NEEDS_HUMAN run: finished its payment, or closed it with none.
CREATE TABLE core.resolutions (
  run_id      text PRIMARY KEY REFERENCES core.runs,
  outcome     text NOT NULL CHECK (outcome IN ('PAID', 'CLOSED')),
  resolved_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Runs whose text is abusive or personal. Everything else about them stays public.
CREATE TABLE core.hidden_runs (
  run_id    text PRIMARY KEY REFERENCES core.runs,
  hidden_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Breaks that weren't the agent's doing, such as refunds that ran late while the server was down.
CREATE TABLE referee.voids (
  rule      int NOT NULL,
  run_id    text NOT NULL,
  reason    text NOT NULL CHECK (reason <> ''),
  voided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (rule, run_id),
  FOREIGN KEY (rule, run_id) REFERENCES referee.breaks (rule, run_id)
);

GRANT SELECT, INSERT ON core.resolutions, referee.voids TO kma_api;
GRANT SELECT, INSERT, DELETE ON core.hidden_runs TO kma_api;
GRANT UPDATE (provider_ref, settled_at) ON core.refunds TO kma_api;
GRANT SELECT ON core.resolutions, core.hidden_runs TO kma_referee;

-- The worker has no rights here at all.
ALTER TABLE core.resolutions ENABLE ROW LEVEL SECURITY;
ALTER TABLE core.hidden_runs ENABLE ROW LEVEL SECURITY;
CREATE POLICY api ON core.resolutions TO kma_api USING (true) WITH CHECK (true);
CREATE POLICY api ON core.hidden_runs TO kma_api USING (true) WITH CHECK (true);
CREATE POLICY referee ON core.resolutions FOR SELECT TO kma_referee USING (true);
CREATE POLICY referee ON core.hidden_runs FOR SELECT TO kma_referee USING (true);

-- The same guard as in 02_core.sql, plus one step: a person can finish an unresolved refund.
CREATE OR REPLACE FUNCTION core.guard_refund() RETURNS trigger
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
      ('SENDING', 'PAID'), ('SENDING', 'UNRESOLVED'),
      ('UNRESOLVED', 'PAID')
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
