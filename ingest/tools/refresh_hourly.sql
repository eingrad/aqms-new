-- Recalculate the hourly averages (readings_hourly) after minutes were sent again (backfill).
--
-- The automatic refresh only covers the last 3 hours (add_continuous_aggregate_policy in
-- schema.sql), so older hours keep their old averages, gaps included, until they are
-- refreshed by hand. Run on the server, in the folder with docker-compose.yml (server/):
--   docker exec -i aqms-db psql -U aqms_ingest -d aqms -v days=30 < ../ingest/tools/refresh_hourly.sql
--
--   days  how many days back to recalculate (optional, default 30): at least back to the
--         oldest minute sent again. The backfill tool prints the number to use.
--
-- It only recalculates the averages from the stored minutes; the minutes themselves are not
-- changed. Safe to run again.

\set ON_ERROR_STOP on
\if :{?days}
\else
  \set days 30
\endif

CALL refresh_continuous_aggregate('readings_hourly',
                                  date_trunc('hour', now() - make_interval(days => :days)),
                                  date_trunc('hour', now()) - interval '1 hour');
