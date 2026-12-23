-- A void excuses what the operator looked at, not whatever the same run does to the same rule later.
ALTER TABLE referee.voids ADD COLUMN detail text;
UPDATE referee.voids v SET detail = b.detail FROM referee.breaks b WHERE b.rule = v.rule AND b.run_id = v.run_id;
ALTER TABLE referee.voids DROP CONSTRAINT voids_rule_run_id_fkey, DROP CONSTRAINT voids_pkey;
ALTER TABLE referee.breaks DROP CONSTRAINT breaks_pkey, ADD PRIMARY KEY (rule, run_id, detail);
ALTER TABLE referee.voids ADD PRIMARY KEY (rule, run_id, detail),
  ADD FOREIGN KEY (rule, run_id, detail) REFERENCES referee.breaks (rule, run_id, detail);
GRANT SELECT ON referee.voids TO kma_referee;
