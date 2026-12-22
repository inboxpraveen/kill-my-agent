-- One login per process, so each can only touch what its job needs.
-- The passwords are for the local stack only. Change them before exposing a database.
DO $$
DECLARE
  login text;
BEGIN
  FOREACH login IN ARRAY ARRAY['worker', 'api', 'provider', 'chaos', 'referee'] LOOP
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'kma_' || login) THEN
      EXECUTE format('CREATE ROLE %I LOGIN PASSWORD %L', 'kma_' || login, login);
    END IF;
  END LOOP;

  -- Owns the few functions that must see across shops. Nobody can log in as it.
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'kma_definer') THEN
    CREATE ROLE kma_definer NOLOGIN BYPASSRLS;
  END IF;
END $$;
