-- The arena keeps every run forever. These keep it quick when there are millions.

-- Everything about one run or one order.
CREATE INDEX ON provider.payouts (reference);
CREATE INDEX ON provider.payouts (order_id);
CREATE INDEX ON provider.calls (reference);
CREATE INDEX ON provider.calls (idempotency_key);
CREATE INDEX ON chaos.kills (run_id);

-- The latest runs, and how many ended how.
CREATE INDEX ON core.runs (created_at);
CREATE INDEX ON core.runs (status);

-- What has happened since the referee last looked.
CREATE INDEX ON core.events (at);
CREATE INDEX ON core.messages (sent_at);
CREATE INDEX ON provider.payouts (created_at);
CREATE INDEX ON core.refunds (run_id) WHERE status IN ('APPROVED', 'SENDING');
