-- The payment provider's own books. The agent has no access to them.
CREATE SCHEMA provider;

CREATE TABLE provider.payouts (
  id              text PRIMARY KEY DEFAULT 'po_' || replace(gen_random_uuid()::text, '-', ''),
  idempotency_key text NOT NULL UNIQUE,
  reference       text NOT NULL,
  order_id        text NOT NULL,
  amount_cents    bigint NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE provider.calls (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  idempotency_key text NOT NULL,
  reference       text,
  outcome         text NOT NULL,  -- paid, repeat, refused, found, not_found
  at              timestamptz NOT NULL DEFAULT clock_timestamp()
);

GRANT USAGE ON SCHEMA provider TO kma_provider, kma_api, kma_referee;
GRANT SELECT, INSERT ON provider.payouts, provider.calls TO kma_provider;
GRANT SELECT ON provider.payouts, provider.calls TO kma_api, kma_referee;
