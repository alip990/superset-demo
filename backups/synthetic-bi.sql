-- Made-up traffic data with the same schemas, tables and columns that 02-bi.sql builds from the
-- real dump. backups/restore.sh loads it when backups/1may-backup.sql is not there, so the demo
-- and the CI tests run without confidential data. Nothing here comes from a real system.
--
-- 3 companies (the national police and two provinces under it), 3 users (one per company),
-- 400 vehicles and about 300,000 speed checks between 2025-01-20 and 2025-05-01, plus four
-- rows exactly at the edges of Nowruz 1404 and of the month Farvardin.
\set ON_ERROR_STOP on
DROP DATABASE IF EXISTS "CrimeManagementDb";
CREATE DATABASE "CrimeManagementDb";
\connect "CrimeManagementDb"

CREATE SCHEMA um_src;
CREATE SCHEMA bi;
CREATE SCHEMA dm_src;

-- ---------- companies and users (foreign tables in the real setup) ----------
CREATE TABLE um_src."Company"("Id" int PRIMARY KEY, "ParentId" int, "Title" text, "Deleted" bool DEFAULT false, "Depth" int);
INSERT INTO um_src."Company" VALUES
  (1, NULL, 'راهنمایی و رانندگی کل کشور', false, 0),
  (2, 1, 'پلیس راهنمایی و رانندگی استان تهران', false, 1),
  (3, 1, 'پلیس راهنمایی و رانندگی استان قم', false, 1);

CREATE TABLE um_src."User"("Id" int PRIMARY KEY, "UserName" text, "FirstName" text, "LastName" text,
                           "Deleted" bool DEFAULT false, "Activated" bool DEFAULT true);
INSERT INTO um_src."User" VALUES
  (1, 'fkreza', 'رضا', 'کشوری', false, true),
  (2, 'fkreza90', 'رضا', 'تهرانی', false, true),
  (3, 'navidahmadian', 'نوید', 'احمدیان', false, true);

CREATE TABLE um_src."UserAttribute"("Id" int PRIMARY KEY, "UserId" int, "CompanyId" int, "Deleted" bool DEFAULT false);
INSERT INTO um_src."UserAttribute" VALUES (1, 1, 1, false), (2, 2, 2, false), (3, 3, 3, false);

-- ancestor includes self, so a user of a company also sees that company
CREATE VIEW bi.company_closure AS
WITH RECURSIVE t AS (
  SELECT "Id" AS ancestor_id, "Id" AS descendant_id FROM um_src."Company" WHERE NOT "Deleted"
  UNION ALL
  SELECT t.ancestor_id, c."Id"
  FROM um_src."Company" c
  JOIN t ON c."ParentId" = t.descendant_id
  WHERE NOT c."Deleted"
) SELECT * FROM t;

-- ---------- vehicles ----------
CREATE TABLE bi.vehicle AS
SELECT i + 1 AS crime_device_id,
       (10 + i % 89)::text || ' ب ' || (100 + i % 899)::text || ' - ایران ' || (10 + i % 80)::text AS plate,
       (ARRAY['اسکانیا', 'ولوو', 'بنز', 'نامشخص'])[1 + i % 4] AS vehicle_model,
       (ARRAY['اتوبوس', 'کامیون'])[1 + i % 2] AS vehicle_usage
FROM generate_series(1, 400) i;
ALTER TABLE bi.vehicle ADD PRIMARY KEY (crime_device_id);

-- ---------- one row per speed check ----------
SELECT setseed(0.1404);
CREATE TABLE bi.violation AS
WITH base AS (
  SELECT i AS id,
         timestamp '2025-01-20' + (random() * (timestamp '2025-05-01' - timestamp '2025-01-20')) AS local_ts,
         (random() < 0.6) AS tehran,
         1 + (random() * 399)::int AS device_id,
         1002001 + (random() * 2.3)::int AS crime_status
  FROM generate_series(1, 300000) i
  UNION ALL  -- edges around Nowruz 1404 (2025-03-21) and the end of Farvardin (2025-04-20)
  SELECT 300000 + n, ts, n % 2 = 0, 1 + n, 1002002
  FROM unnest(ARRAY[timestamp '2025-03-20 23:59:59', '2025-03-21 00:00:00',
                    '2025-04-20 23:59:59', '2025-04-21 00:00:00']) WITH ORDINALITY AS e(ts, n)
)
SELECT b.id,
       b.local_ts AS occurred_at,
       b.local_ts::date AS occurred_date,
       extract(hour FROM b.local_ts)::int AS hour_of_day,
       CASE WHEN b.tehran THEN 'تهران' ELSE 'قم' END AS province,
       c."Id" AS company_id, c."Title" AS company, pc."Title" AS parent_company,
       CASE b.crime_status WHEN 1002002 THEN 'دارای تخلف' WHEN 1002003 THEN 'لیست سیاه' ELSE 'بدون خلافی' END AS status,
       (b.crime_status <> 1002001)::int AS is_violation,
       (ARRAY['آزادراه تهران - قم', 'جاده قدیم قم', 'کمربندی قم', 'نامشخص'])[1 + b.id % 4] AS location,
       35.0 + (b.id % 1000) / 2000.0 AS lat,
       50.9 + (b.id % 777) / 1500.0 AS lon,
       round((35.0 + (b.id % 1000) / 2000.0)::numeric, 3)::float8 AS lat_grid,
       round((50.9 + (b.id % 777) / 1500.0)::numeric, 3)::float8 AS lon_grid,
       b.device_id,
       1000 + b.device_id AS driver_id,
       'راننده ' || b.device_id AS driver_name,
       v.plate, v.vehicle_model, v.vehicle_usage
FROM base b
JOIN um_src."Company" c ON c."Id" = CASE WHEN b.tehran THEN 2 ELSE 3 END
LEFT JOIN um_src."Company" pc ON pc."Id" = c."ParentId"
LEFT JOIN bi.vehicle v ON v.crime_device_id = b.device_id;

ALTER TABLE bi.violation ADD PRIMARY KEY (id);
CREATE INDEX ON bi.violation (occurred_at);
CREATE INDEX ON bi.violation (company_id);
ANALYZE bi.violation;

-- ---------- read-only role for Superset (demo password) ----------
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'bi_reader') THEN
    CREATE ROLE bi_reader LOGIN PASSWORD 'bi_reader';
  END IF;
END $$;
GRANT CONNECT ON DATABASE "CrimeManagementDb" TO bi_reader;
GRANT USAGE ON SCHEMA bi, um_src, dm_src TO bi_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA bi, um_src, dm_src TO bi_reader;
