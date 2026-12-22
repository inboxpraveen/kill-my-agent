CREATE SCHEMA referee;

-- Only ever added to. The referee has no right to change or delete a break.
CREATE TABLE referee.breaks (
  rule     int NOT NULL CHECK (rule BETWEEN 1 AND 7),
  run_id   text NOT NULL,
  detail   text NOT NULL,
  found_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (rule, run_id)
);

-- When the last full check started, so a clean board can be told from a dead referee.
CREATE TABLE referee.last_check (
  only_row   boolean PRIMARY KEY DEFAULT true CHECK (only_row),
  started_at timestamptz NOT NULL
);

GRANT USAGE ON SCHEMA referee TO kma_referee, kma_api;
GRANT SELECT, INSERT ON referee.breaks TO kma_referee;
GRANT SELECT, INSERT, UPDATE ON referee.last_check TO kma_referee;
GRANT SELECT ON referee.breaks, referee.last_check TO kma_api;
