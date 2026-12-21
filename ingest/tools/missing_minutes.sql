-- Minutes missing on the server for one station, as gaps (first and last missing minute).
--
-- Run on the server, in the folder with docker-compose.yml (server/):
--   docker exec -i aqms-db psql -U aqms_ingest -d aqms -v station=TNBJ-AQMS1 < ../ingest/tools/missing_minutes.sql
--
--   station  the station_id, as in the logger's config.yaml (required)
--   days     how many days back to look (optional, default 30: -v days=30). The logger keeps
--            retention_days of data (default 30), so an older gap cannot be filled from it.
--
-- It checks from the station's first minute on the server (never before the station existed)
-- up to two minutes ago (the newest minutes may still be on their way), and prints a summary,
-- then the gaps, oldest first. Read only.
--
-- To fill the gaps from the logger's own database, save this whole output as a text file on
-- the station PC and give it to the logger's backfill tool (logger/deploy/backfill.md).

\set ON_ERROR_STOP on
\if :{?station}
\else
  \echo 'Say which station: -v station=<station_id> (station_id in the logger config.yaml)'
  \quit
\endif
\if :{?days}
\else
  \set days 30
\endif

-- the period, fixed once so that the summary and the gap list agree
SELECT date_trunc('minute', greatest(now() - make_interval(days => :days), min(time))) AS first_minute,
       date_trunc('minute', now()) - interval '2 minutes' AS last_minute,
       min(time) IS NOT NULL AS station_known
FROM readings
WHERE station_id = :'station'
\gset

\if :station_known
\else
  \echo 'The server has no data at all for station' :station '- check the name (station_id in the logger config.yaml).'
  \quit
\endif

-- summary
SELECT :'station' AS station,
       to_char(:'first_minute'::timestamptz AT TIME ZONE 'Asia/Kuala_Lumpur', 'YYYY-MM-DD HH24:MI') AS from_myt,
       to_char(:'last_minute'::timestamptz AT TIME ZONE 'Asia/Kuala_Lumpur', 'YYYY-MM-DD HH24:MI') AS to_myt,
       c.checked AS minutes_checked,
       s.stored AS minutes_stored,
       c.checked - s.stored AS minutes_missing
FROM (SELECT greatest(0, (extract(epoch FROM :'last_minute'::timestamptz - :'first_minute'::timestamptz) / 60)::int + 1)
             AS checked) c,
     (SELECT count(*) AS stored
      FROM readings
      WHERE station_id = :'station'
        AND time BETWEEN :'first_minute' AND :'last_minute'
        AND time = date_trunc('minute', time)) s;

-- the gaps
WITH stored AS (
    SELECT time
    FROM readings
    WHERE station_id = :'station' AND time BETWEEN :'first_minute' AND :'last_minute'
),
missing AS (
    SELECT e.minute
    FROM generate_series(:'first_minute'::timestamptz, :'last_minute'::timestamptz,
                         interval '1 minute') AS e(minute)
    LEFT JOIN stored s ON s.time = e.minute
    WHERE s.time IS NULL
),
gaps AS (
    -- consecutive missing minutes share the same value of (minute - n minutes)
    SELECT minute, minute - (row_number() OVER (ORDER BY minute)) * interval '1 minute' AS gap
    FROM missing
)
SELECT to_char(min(minute) AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS first_missing_utc,
       to_char(max(minute) AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') AS last_missing_utc,
       count(*) AS minutes,
       to_char(min(minute) AT TIME ZONE 'Asia/Kuala_Lumpur', 'YYYY-MM-DD HH24:MI') AS from_myt,
       to_char(max(minute) AT TIME ZONE 'Asia/Kuala_Lumpur', 'YYYY-MM-DD HH24:MI') AS to_myt
FROM gaps
GROUP BY gap
ORDER BY min(minute);
