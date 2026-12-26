# Jalali dates in this demo

How the [superset-jalali](https://github.com/alip990/superset-jalali) plugin is installed
and used by the traffic dashboards. The plugin's own documentation covers the macros and
the date picker in general.

## How it is wired

The image installs [superset-jalali](https://github.com/alip990/superset-jalali), pinned by
`SUPERSET_JALALI_REF` in `superset/Dockerfile` to
`599ec09e6aef207b1ce2628662cd468ba45d1fe4`. A Node 22 stage builds its frontend;
a Python 3.11 stage builds the wheel and checks that its manifest and named JS bundle
are included. The final Superset 6.1.0 stage installs that wheel. Once the package
is published on PyPI, replace the two build stages with a pinned package install.

Keep these as the **last two lines** of `superset/superset_config.py` so the plugin
merges the existing feature flags and `get_guest_user_attribute` Jinja helper:

```python
from superset_jalali import init_jalali
init_jalali(globals())
```

`JALALI = {"sql_min_year": 1400, "sql_max_year": 1410}` limits the SQL calendar join
for the backup's 1403–1404 data. Dates outside this window have NULL display columns.
The picker has its own wider calendar. `TZ=Asia/Tehran` keeps rolling presets on
Tehran's server date.

The direct-login dashboard uses the **physical** dataset `bi.violation`. Bootstrap
adds the plugin's Jalali calculated columns to it on `occurred_at`:

```bash
superset jalali add-columns --dataset <id of bi.violation> --column occurred_at
```

Each column is one expression such as `{{ jalali('occurred_at', 'month_name') }}`;
no SQL is needed.
`occurred_at` stays the dataset's temporal default column.

The embedded dashboard keeps the **virtual** dataset `violation_scoped`, because the
guest's company list is applied in its SQL:

```sql
SELECT v.*, {{ jalali_columns('v.occurred_at') }}
FROM bi.violation v
{{ jalali_join('v.occurred_at') }}
WHERE 1=1 ... -- get_guest_user_attribute('allowed_companies')
```

`occurred_at` is already Tehran local time without a timezone. The scoped dataset
adds the existing guest company list with `get_guest_user_attribute`, `where_in`,
and an empty-list condition that returns no rows. Its cache keys include that list.

The plugin provides `jalali_year`, `jalali_month_num`, `jalali_day`, `jalali_date`
(`1403/07/18`), `jalali_date_int`, `jalali_month_name`, `jalali_season`, `jalali_weekday`,
`jalali_weekday_num` (Saturday = 1 … Friday = 7), `jalali_week_of_year` (week 1 contains
1 Farvardin), `week_start` (the Saturday as Gregorian text, `2024-10-05`; no `jalali_`
prefix) and `jalali_week_start_date` (the same Saturday in Jalali, `1403/07/14`). Use either
`week_start` column for weekly charts.
The BI table stores only Gregorian dates.

The overview tab has two heatmaps: «نقشه حرارتی روز × ساعت» (`hour_of_day` ×
`jalali_date`) and «نقشه حرارتی روز هفته × ماه» (`jalali_weekday_num` ×
`jalali_month_num`), both sorted *Axis ascending*. The «تاریخ» filter can also take a
time of day («با ساعت»), which suits the `occurred_at` timestamp.

The «تاریخ» Time range filter in both dashboards uses the Jalali calendar, including
inside the embedded app. Its end date is inclusive: 1404/01/01–1404/01/31 filters
`occurred_at >= '2025-03-21' AND occurred_at < '2025-04-21'`.
**Every traffic chart, including deck.gl maps, must keep the `occurred_at`
`TEMPORAL_RANGE` time pill with comparator `No filter`**, and `occurred_at` must
remain the dataset's temporal default column. The date-less «ناوگان ثبت‌شده» fleet
chart has no time pill and is excluded from time filter scope.

Explore keeps Superset's Gregorian picker. Calendar presets such as «این ماه» save
fixed dates; rolling presets such as «۷ روز اخیر» follow today and may return no
rows for this historical backup. To restore the stock dashboard picker, add
`"datefilter_enabled": False` to `JALALI`, restart Superset, and fully reload.
The macros and saved ranges still work.

## Upgrade the Jalali integration on existing volumes

Keep the restored backup volume. Rebuild the images, recreate only the BI layer,
then reset only Superset metadata (old datasets refer to removed display columns,
and the direct dataset changed from virtual `violation_jalali` to physical
`bi.violation`).
The metadata reset deletes local Superset users and custom dashboards; bootstrap
recreates the two demo dashboards, direct demo users, and their access rules.

```bash
docker compose build superset-init superset superset-bootstrap embed-app
docker compose stop superset embed-app
docker compose exec -T backup-db psql -U postgres < backups/02-bi.sql
docker compose rm -sf db
docker volume rm superset-demo_pgdata
docker compose up -d
docker compose logs -f superset-bootstrap
```

Wait for `TRAFFIC_BOOTSTRAP_DONE`. Do not remove `superset-demo_backupdata` or use
`docker compose down -v` during this upgrade: the large dump does not need restoring.

```bash
curl -f http://localhost:8088/superset-jalali/health
```

Logged-in `/dynamic-plugins/api/read` should return HTTP 200 with one plugin.

Picker screenshots: [Superset](screenshots/superset-jalali-picker.png) and
[embedded app](screenshots/embedded-jalali-picker.png).
