-- The worker follows the rules, but its code could have a bug. These are things a bug could still do
-- to other runs, or to the evidence.

-- The times are what rule 3, 5 and 7 are judged by, so the database writes them itself. One absurd
-- approved_at also used to stop every worker and the referee, because both do sums with it.
CREATE FUNCTION core.stamp_refund() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
  IF NEW.status = 'APPROVED' AND OLD.status IS DISTINCT FROM 'APPROVED' THEN
    NEW.approved_at := clock_timestamp();
  ELSE
    NEW.approved_at := OLD.approved_at;  -- null for a new refund
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER stamp_refund BEFORE INSERT OR UPDATE ON core.refunds
FOR EACH ROW EXECUTE FUNCTION core.stamp_refund();

CREATE FUNCTION core.stamp_run() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
  IF NEW.status = OLD.status THEN
    NEW.finished_at := OLD.finished_at;
  ELSIF OLD.status IN ('PAID', 'DECLINED', 'NEEDS_HUMAN') THEN
    RAISE EXCEPTION 'run % has ended', OLD.id;
  ELSIF NEW.status IN ('PAID', 'DECLINED', 'NEEDS_HUMAN') THEN
    NEW.finished_at := clock_timestamp();
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER stamp_run BEFORE UPDATE ON core.runs
FOR EACH ROW EXECUTE FUNCTION core.stamp_run();

-- Nobody can write a time, a budget or a limit any more. New rows get the defaults.
REVOKE INSERT ON core.refunds, core.model_calls, core.events, core.messages FROM kma_worker;
REVOKE INSERT ON core.runs, core.approvals, core.events, core.messages FROM kma_api;
REVOKE INSERT ON provider.payouts FROM kma_provider;
REVOKE UPDATE (approved_at) ON core.refunds FROM kma_worker, kma_api;
REVOKE UPDATE (finished_at) ON core.runs FROM kma_worker, kma_api;
GRANT INSERT (run_id, shop_id, order_id, amount_cents, idempotency_key, status) ON core.refunds TO kma_worker;
GRANT INSERT (run_id, reserved_tokens, free) ON core.model_calls TO kma_worker;
GRANT INSERT (run_id, epoch, kind, payload) ON core.events TO kma_worker, kma_api;
GRANT INSERT (run_id, body) ON core.messages TO kma_worker, kma_api;
GRANT INSERT (id, shop_id, order_id, message, script) ON core.runs TO kma_api;
GRANT INSERT (run_id, amount_cents, approved, decided_by) ON core.approvals TO kma_api;
GRANT INSERT (idempotency_key, reference, order_id, amount_cents) ON provider.payouts TO kma_provider;

-- It ran before the row was written, so a refund that then wasn't (ON CONFLICT DO NOTHING) had already
-- reserved money, even on an order of the other shop.
DROP TRIGGER guard_refund ON core.refunds;
CREATE TRIGGER guard_refund AFTER INSERT OR UPDATE ON core.refunds
FOR EACH ROW EXECUTE FUNCTION core.guard_refund();

-- Using up another run's key would keep that run from ever being paid.
ALTER TABLE core.refunds ADD CONSTRAINT own_key CHECK (idempotency_key = 'refund:' || run_id);
