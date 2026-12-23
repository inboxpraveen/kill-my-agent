-- The referee now says this in other words. Without the first line it would take every late refund for a
-- new one, even those that were voided. It also keeps no more than 300 characters.
UPDATE referee.breaks SET detail =
  regexp_replace(detail, '^Approved, but still \w+ after the (\S+) limit\.$', 'Approved, but not finished within \1.')
WHERE rule = 3;
UPDATE referee.breaks SET detail = left(detail, 300) WHERE length(detail) > 300;

-- A void excuses what the operator looked at, not whatever the same run does to the same rule later.
ALTER TABLE referee.voids ADD COLUMN detail text;
UPDATE referee.voids v SET detail = b.detail FROM referee.breaks b WHERE b.rule = v.rule AND b.run_id = v.run_id;
ALTER TABLE referee.voids DROP CONSTRAINT voids_rule_run_id_fkey, DROP CONSTRAINT voids_pkey;
ALTER TABLE referee.breaks DROP CONSTRAINT breaks_pkey, ADD PRIMARY KEY (rule, run_id, detail);
ALTER TABLE referee.voids ADD PRIMARY KEY (rule, run_id, detail),
  ADD FOREIGN KEY (rule, run_id, detail) REFERENCES referee.breaks (rule, run_id, detail);
GRANT SELECT ON referee.voids TO kma_referee;
