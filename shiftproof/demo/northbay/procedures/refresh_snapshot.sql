-- Nightly snapshot, called by the scheduler.
CREATE OR REPLACE FUNCTION refresh_snapshot() RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  DELETE FROM daily_snapshot WHERE day = CURRENT_DATE;
  INSERT INTO daily_snapshot (day, orders, revenue)
  SELECT CURRENT_DATE, COUNT(*), SUM(amount_cents) / 100.0 FROM stg_orders;
  RAISE NOTICE 'snapshot done';
END;
$$;
