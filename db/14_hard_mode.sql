-- Hard mode: the payment provider knows no idempotency keys, so asking twice pays twice.
ALTER TABLE core.runs ADD COLUMN hard boolean NOT NULL DEFAULT false;
GRANT INSERT (hard) ON core.runs TO kma_api;

-- Its books list such payouts without a key. Nothing here stops a second one for the same reference,
-- because that is the point.
ALTER TABLE provider.payouts ALTER COLUMN idempotency_key DROP NOT NULL;
ALTER TABLE provider.calls ALTER COLUMN idempotency_key DROP NOT NULL;
