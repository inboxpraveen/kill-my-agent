CREATE SCHEMA chaos;

CREATE TABLE chaos.kill_plans (
  run_id     text NOT NULL,
  point      text NOT NULL,
  times_left int NOT NULL CHECK (times_left >= 0),
  PRIMARY KEY (run_id, point)
);

CREATE TABLE chaos.kills (
  id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id text NOT NULL,
  point  text NOT NULL,
  pid    int NOT NULL,
  at     timestamptz NOT NULL DEFAULT clock_timestamp()
);

GRANT USAGE ON SCHEMA chaos TO kma_chaos, kma_api;
GRANT SELECT, UPDATE (times_left) ON chaos.kill_plans TO kma_chaos;
GRANT INSERT ON chaos.kills TO kma_chaos;
GRANT INSERT ON chaos.kill_plans TO kma_api;
GRANT SELECT ON chaos.kills TO kma_api;
