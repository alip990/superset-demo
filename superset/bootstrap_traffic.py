"""Vehicle dashboard on the restored backup.

Company and user rows stay in UserManagementDb (um."Company", um."User").
The embedded copy filters with get_guest_user_attribute('allowed_companies').
A direct login whose username matches um."User" sees that company and every company below it.
"""
import json
import subprocess

import psycopg2
import requests

from deploy_settings import Env, SettingsError

env = Env()
URL = env.text("SUPERSET_URL", "http://superset:8088")
MAP_TILE_URL = env.text("MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
BASEMAP = f"tile://{MAP_TILE_URL}"
DB_NAME = "Traffic BI (backup)"
# The read-only connection the charts query through. Only the demo has a default: its own backup-db.
DEMO_BI_URI = "postgresql+psycopg2://bi_reader:bi_reader@backup-db:5432/CrimeManagementDb"
BI_DATABASE_URI = env.secret("BI_DATABASE_URI", DEMO_BI_URI, min_length=1)
# Sites allowed to embed the dashboard. Empty means any, which only the demo should use.
EMBED_ORIGINS = env.origins("SUPERSET_EMBED_ORIGINS")
API_KEY = env.text("SUPERSET_ADMIN_API_KEY")
if not env.demo:
    if not API_KEY:
        env.problems.append("SUPERSET_ADMIN_API_KEY is not set (this job signs in with it)")
    if "bi_reader:bi_reader@" in BI_DATABASE_URI:
        env.problems.append("BI_DATABASE_URI uses the demo password of bi_reader")
try:
    env.check("The traffic bootstrap cannot run with these settings")
except SettingsError as exc:
    raise SystemExit(f"\n{exc}\n") from None
s = requests.Session()


def login():
    # SUPERSET_ADMIN_API_KEY acts as the admin user; without it, use the demo's admin / admin login.
    token = API_KEY or s.post(
        f"{URL}/api/v1/security/login",
        json={"username": "admin", "password": "admin", "provider": "db", "refresh": True},
        timeout=60,
    ).json()["access_token"]
    s.headers["Authorization"] = f"Bearer {token}"
    s.headers["X-CSRFToken"] = s.get(f"{URL}/api/v1/security/csrf_token/", timeout=60).json()["result"]
    s.headers["Referer"] = URL


def api(method, path, **kw):
    kw.setdefault("timeout", 300)
    r = s.request(method, f"{URL}/api/v1/{path}", **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:800]}")
    return r.json()


def find(resource, col, value):
    q = json.dumps({"filters": [{"col": col, "opr": "eq", "value": value}]})
    res = api("GET", f"{resource}/?q={q}")["result"]
    return res[0]["id"] if res else None


login()

db_id = find("database", "database_name", DB_NAME) or api("POST", "database/", json={
    "database_name": DB_NAME,
    "sqlalchemy_uri": BI_DATABASE_URI,
    "expose_in_sqllab": True,
})["id"]


def dataset(name, sql=None, schema="bi"):
    ds = find("dataset", "table_name", name)
    body = {"database": db_id, "schema": schema, "table_name": name}
    if sql:
        body["sql"] = sql
    if ds:
        if sql:
            api("PUT", f"dataset/{ds}", json={"sql": sql})
        return ds
    return api("POST", "dataset/", json=body)["id"]


# Direct logins: the physical table, with Jalali calculated columns added by the plugin's CLI.
violation_ds = dataset("violation")
api("PUT", f"dataset/{violation_ds}", json={"main_dttm_col": "occurred_at"})
subprocess.run(["superset", "jalali", "add-columns", "--dataset", str(violation_ds), "--column", "occurred_at"],
               check=True)
vehicle_ds = dataset("vehicle")
# Embedded: a virtual dataset, because the guest's company list is applied in its SQL.
violation_scoped_ds = dataset("violation_scoped", sql="""SELECT v.*, {{ jalali_columns('v.occurred_at') }}
FROM bi.violation v
{{ jalali_join('v.occurred_at') }}
WHERE 1=1
{% set allowed_companies = get_guest_user_attribute('allowed_companies', escape_result=False) %}
{% if allowed_companies %}
  AND v.company_id IN {{ allowed_companies | where_in }}
{% else %}
  AND 1=0
{% endif %}""")

# Sync virtual columns before choosing the temporal column; preserve the other columns.
api("PUT", f"dataset/{violation_scoped_ds}/refresh")
columns = api("GET", f"dataset/{violation_scoped_ds}")["result"]["columns"]
api("PUT", f"dataset/{violation_scoped_ds}?override_columns=false", json={
    "main_dttm_col": "occurred_at",
    "columns": [{"id": col["id"], "column_name": col["column_name"],
                 "is_dttm": True if col["column_name"] == "occurred_at" else col["is_dttm"]}
                for col in columns],
})

# ---------- metrics & helpers ----------
def metric(sql, label):
    return {"expressionType": "SQL", "sqlExpression": sql, "label": label}

CHECKS = metric("COUNT(*)", "تعداد پایش")
VIOLATIONS = metric("SUM(is_violation)", "تعداد تخلف")
RATE = metric("AVG(is_violation)", "نرخ تخلف")
VEHICLES = metric("COUNT(DISTINCT device_id)", "خودروهای پایش‌شده")
DRIVERS = metric("COUNT(DISTINCT driver_id)", "رانندگان")
ONLY_VIOLATIONS = [{"expressionType": "SQL", "clause": "WHERE", "sqlExpression": "is_violation = 1"}]
TIME_FILTER = {"expressionType": "SIMPLE", "subject": "occurred_at", "operator": "TEMPORAL_RANGE",
               "comparator": "No filter", "clause": "WHERE"}

# Qom <-> Tehran freeway corridor
VIEWPORT = {"longitude": 51.05, "latitude": 35.1, "zoom": 8.6, "bearing": 0, "pitch": 0}
VIEWPORT_3D = {**VIEWPORT, "zoom": 8.8, "bearing": -12, "pitch": 50}
SPATIAL = {"type": "latlong", "latCol": "lat_grid", "lonCol": "lon_grid"}


def chart(name, viz, params, ds):
    cid = find("chart", "slice_name", name)
    params = {"viz_type": viz, "datasource": f"{ds}__table", "adhoc_filters": [], **params}
    if ds in (violation_ds, violation_scoped_ds):
        params["adhoc_filters"] = [*params["adhoc_filters"], TIME_FILTER]
    body = {"slice_name": name, "viz_type": viz, "datasource_id": ds, "datasource_type": "table",
            "params": json.dumps(params)}
    if cid:
        api("PUT", f"chart/{cid}", json=body)
        return cid
    return api("POST", "chart/", json=body)["id"]


def make_charts(ds, suffix, names):
    """All charts of the traffic dashboard on dataset ds; suffix keeps chart names unique.
    Fills names with {chart id: title without suffix}."""
    def c(name, viz, params):
        cid = chart(name + suffix, viz, params, ds)
        names[cid] = name
        return cid

    def kpi(name, m, fmt=",d"):
        return c(name, "big_number_total", {"metric": m, "y_axis_format": fmt, "header_font_size": 0.4,
                                            "subheader_font_size": 0.15})

    return {
        # ---- KPIs ----
        "k_checks": kpi("کل پایش‌های سرعت", CHECKS),
        "k_viol": kpi("تخلفات سرعت", VIOLATIONS),
        "k_rate": kpi("نرخ تخلف", RATE, ".1%"),
        "k_veh": kpi("خودروهای پایش‌شده", VEHICLES),
        "k_drv": kpi("رانندگان", DRIVERS),
        "gauge": c("شاخص تخلف (درصد)", "gauge_chart", {
            "metric": metric("ROUND(100.0 * AVG(is_violation), 1)", "درصد تخلف"), "min_val": 0, "max_val": 100,
            "start_angle": 225, "end_angle": -45, "font_size": 14, "number_format": "SMART_NUMBER",
            "show_progress": True, "overlap": True, "round_cap": True, "split_number": 10,
            "show_axis_line_ticks": False, "show_split_line": False, "row_limit": 10,
            "intervals": "20,40,100", "interval_color_indices": "4,5,1", "color_scheme": "supersetColors",
        }),
        # ---- company / overview ----
        "sunburst": c("ساختار سازمانی: کشور ← استان ← وضعیت", "sunburst_v2", {
            "columns": ["parent_company", "company", "status"], "metric": CHECKS, "secondary_metric": VIOLATIONS,
            "color_scheme": "supersetColors", "linear_color_scheme": "superset_seq_1", "label_type": "key",
            "show_labels": True, "show_labels_threshold": 3, "show_total": True, "number_format": "SMART_NUMBER",
            "row_limit": 1000,
        }),
        "status": c("سهم وضعیت پایش‌ها", "pie", {
            "groupby": ["status"], "metric": CHECKS, "row_limit": 10, "donut": True, "show_labels": True,
            "label_type": "key_percent", "labels_outside": True, "show_legend": True, "legendOrientation": "bottom",
            "number_format": "SMART_NUMBER", "color_scheme": "supersetColors",
        }),
        "company_bar": c("مقایسه پلیس استان‌ها", "echarts_timeseries_bar", {
            "x_axis": "company", "metrics": [CHECKS, VIOLATIONS], "groupby": [], "row_limit": 100,
            "orientation": "vertical", "show_legend": True, "legendOrientation": "top", "show_value": True,
            "y_axis_format": "SMART_NUMBER", "x_axis_sort_asc": True, "rich_tooltip": True,
            "color_scheme": "supersetColors",
        }),
        "daily": c("پایش‌ها و تخلفات روزانه (شمسی)", "echarts_timeseries_bar", {
            "x_axis": "jalali_date", "metrics": [CHECKS], "groupby": ["status"], "stack": "Stack",
            "row_limit": 1000, "x_axis_sort": "jalali_date", "x_axis_sort_asc": True, "show_legend": True,
            "legendOrientation": "top", "y_axis_format": "SMART_NUMBER", "rich_tooltip": True,
            "color_scheme": "supersetColors",
        }),
        "hourly": c("الگوی ساعتی تخلفات", "echarts_area", {
            "x_axis": "hour_of_day", "metrics": [VIOLATIONS], "groupby": ["company"], "row_limit": 1000,
            "x_axis_sort": "hour_of_day", "x_axis_sort_asc": True, "stack": "Stack", "opacity": 0.4,
            "markerEnabled": True, "markerSize": 4, "show_legend": True, "legendOrientation": "top",
            "y_axis_format": "SMART_NUMBER", "rich_tooltip": True, "x_axis_title": "ساعت",
            "color_scheme": "supersetColors",
        }),
        "day_hour": c("نقشه حرارتی روز × ساعت", "heatmap_v2", {
            "x_axis": "hour_of_day", "groupby": "jalali_date", "metric": VIOLATIONS, "row_limit": 10000,
            "linear_color_scheme": "red_yellow_blue", "normalize_across": "heatmap", "legend_type": "continuous",
            "show_legend": True, "show_values": False, "show_percentage": False, "sort_x_axis": "alpha_asc",
            "sort_y_axis": "alpha_asc", "left_margin": "auto", "bottom_margin": "auto", "xscale_interval": -1,
            "yscale_interval": -1, "y_axis_format": "SMART_NUMBER", "value_bounds": [None, None],
        }),
        # weekday_num: 1 = Saturday … 7 = Friday; both axes are numbers, so "Axis ascending" sorts them in order.
        "weekday_month": c("نقشه حرارتی روز هفته × ماه", "heatmap_v2", {
            "x_axis": "jalali_weekday_num", "groupby": "jalali_month_num", "metric": VIOLATIONS,
            "row_limit": 10000, "linear_color_scheme": "red_yellow_blue", "normalize_across": "heatmap",
            "legend_type": "continuous", "show_legend": True, "show_values": True, "show_percentage": False,
            "sort_x_axis": "alpha_asc", "sort_y_axis": "alpha_asc", "left_margin": "auto",
            "bottom_margin": "auto", "xscale_interval": -1, "yscale_interval": -1,
            "y_axis_format": "SMART_NUMBER", "value_bounds": [None, None],
        }),
        # Superset's stock Calendar Heatmap (cal_heatmap): Gregorian month blocks, shown only to check its type.
        "cal_heatmap": c("نقشه حرارتی تقویم (نوع پیش‌فرض سوپرست)", "cal_heatmap", {
            "granularity_sqla": "occurred_at", "time_grain_sqla": "P1D", "time_range": "2025-01-20 : 2025-05-10",
            "domain_granularity": "month", "subdomain_granularity": "day", "metrics": [CHECKS],
            "linear_color_scheme": "blue_white_yellow", "cell_size": 14, "cell_padding": 2, "cell_radius": 0,
            "steps": 10, "y_axis_format": "SMART_NUMBER", "show_legend": True, "show_values": False,
            "show_metric_name": True, "x_axis_time_format": "jalali_date",
        }),
        # ---- maps ----
        "hex": c("نقشه سه‌بعدی کانون‌های تخلف", "deck_hex", {
            "spatial": SPATIAL, "size": VIOLATIONS, "adhoc_filters": ONLY_VIOLATIONS, "mapbox_style": BASEMAP,
            "extruded": True, "grid_size": 900, "js_agg_function": "sum", "row_limit": 10000,
            "color_picker": {"r": 224, "g": 67, "b": 85, "a": 1}, "viewport": VIEWPORT_3D,
        }),
        "heat": c("نقشه تراکم پایش‌ها", "deck_heatmap", {
            "spatial": SPATIAL, "size": CHECKS, "mapbox_style": BASEMAP, "row_limit": 10000,
            "intensity": 1, "radius_pixels": 25, "aggregation": "SUM", "linear_color_scheme": "oranges",
            "viewport": VIEWPORT,
        }),
        "scatter": c("نقاط تخلف به تفکیک پلیس استان", "deck_scatter", {
            "spatial": SPATIAL, "adhoc_filters": ONLY_VIOLATIONS, "mapbox_style": BASEMAP, "row_limit": 10000,
            "point_radius_fixed": {"type": "metric", "value": VIOLATIONS}, "point_unit": "square_m",
            "multiplier": 1, "min_radius": 3, "max_radius": 40, "dimension": "company",
            "color_scheme": "supersetColors", "color_picker": {"r": 0, "g": 122, "b": 135, "a": 0.8},
            "viewport": VIEWPORT,
        }),
        # ---- roads, vehicles, drivers ----
        "roads": c("پرتخلف‌ترین محورها", "echarts_timeseries_bar", {
            "x_axis": "location", "metrics": [VIOLATIONS], "groupby": [], "row_limit": 10,
            "orientation": "horizontal", "show_value": True, "show_legend": False, "y_axis_format": "SMART_NUMBER",
            "x_axis_sort": "تعداد تخلف", "x_axis_sort_asc": False, "color_scheme": "supersetColors",
        }),
        "treemap": c("تخلفات: پلیس استان ← محور", "treemap_v2", {
            "groupby": ["company", "location"], "metric": VIOLATIONS, "row_limit": 100, "show_labels": True,
            "show_upper_labels": True, "label_type": "key_value", "number_format": "SMART_NUMBER",
            "color_scheme": "supersetColors",
        }),
        "models": c("تخلفات به تفکیک مدل خودرو", "pie", {
            "groupby": ["vehicle_model"], "metric": VIOLATIONS, "row_limit": 20, "donut": False,
            "show_labels": True, "label_type": "key_percent", "show_legend": True, "legendOrientation": "bottom",
            "number_format": "SMART_NUMBER", "color_scheme": "supersetColors", "rose_type": "radius",
        }),
        "vehicles": c("خودروهای پرتخلف", "table", {
            "query_mode": "aggregate", "groupby": ["plate", "vehicle_model", "vehicle_usage", "company"],
            "metrics": [VIOLATIONS, CHECKS, RATE], "all_columns": [], "row_limit": 20, "order_desc": True,
            "timeseries_limit_metric": VIOLATIONS, "server_pagination": False, "show_cell_bars": True,
            "column_config": {"نرخ تخلف": {"d3NumberFormat": ".1%"}},
        }),
        "drivers": c("رانندگان پرتخلف", "table", {
            "query_mode": "aggregate", "groupby": ["driver_name", "plate", "company"],
            "metrics": [VIOLATIONS, CHECKS, RATE], "all_columns": [], "row_limit": 20, "order_desc": True,
            "timeseries_limit_metric": VIOLATIONS, "server_pagination": False, "show_cell_bars": True,
            "column_config": {"نرخ تخلف": {"d3NumberFormat": ".1%"}},
        }),
    }


INTRO = """<div class="traffic-intro">
<h3>پایش سرعت محور تهران - قم</h3>
<p>داده‌های نسخه بتا (پشتیبان ۱۱ اردیبهشت ۱۴۰۴): ثبت سرعت دستگاه‌های نصب‌شده روی ناوگان اتوبوس و کامیون.
هر پلیس استان فقط داده‌های حوزه خود و زیرمجموعه‌هایش را می‌بیند؛ پلیس کل کشور همه را.</p>
</div>"""


def build_dashboard(ds, slug, title, suffix="", extra_fleet_row=None):
    """Tabbed dashboard: header + KPI row above three tabs. Returns (dashboard id, charts)."""
    ids = {}
    charts = make_charts(ds, suffix, ids)
    names = {key: ids[cid] for key, cid in charts.items()} if suffix else {}
    pos = {"DASHBOARD_VERSION_KEY": "v2",
           "ROOT_ID": {"type": "ROOT", "id": "ROOT_ID", "children": ["GRID_ID"]},
           "GRID_ID": {"type": "GRID", "id": "GRID_ID", "children": [], "parents": ["ROOT_ID"]},
           "HEADER_ID": {"type": "HEADER", "id": "HEADER_ID", "meta": {"text": title}}}

    def add(node, parents):
        node["parents"] = parents
        pos[node["id"]] = node
        pos[parents[-1]]["children"].append(node["id"])

    def row(rid, parents, items):
        add({"type": "ROW", "id": rid, "children": [], "meta": {"background": "BACKGROUND_TRANSPARENT"}}, parents)
        for key, width, height in items:
            if key.startswith("MD:"):
                add({"type": "MARKDOWN", "id": f"MARKDOWN-{rid}", "children": [],
                     "meta": {"width": width, "height": height, "code": key[3:]}}, parents + [rid])
            else:
                meta = {"chartId": charts[key], "width": width, "height": height}
                if key in names:  # show the chart title without the uniqueness suffix
                    meta["sliceNameOverride"] = names[key]
                add({"type": "CHART", "id": f"CHART-{key}", "children": [], "meta": meta}, parents + [rid])


    G = ["ROOT_ID", "GRID_ID"]
    row("ROW-intro", G, [("MD:" + INTRO, 12, 22)])
    row("ROW-kpi", G, [("k_checks", 2, 30), ("k_viol", 2, 30), ("k_rate", 2, 30),
                       ("k_veh", 2, 30), ("k_drv", 2, 30), ("gauge", 2, 30)])
    add({"type": "TABS", "id": "TABS-main", "children": [], "meta": {}}, G)
    T = G + ["TABS-main"]
    tabs = {"TAB-overview": "نمای کلی و سازمان", "TAB-maps": "نقشه‌ها", "TAB-fleet": "محورها، خودروها و رانندگان"}
    for tid, tab_title in tabs.items():
        add({"type": "TAB", "id": tid, "children": [], "meta": {"text": tab_title, "defaultText": tab_title}}, T)

    row("ROW-o1", T + ["TAB-overview"], [("sunburst", 5, 80), ("company_bar", 4, 80), ("status", 3, 80)])
    row("ROW-o2", T + ["TAB-overview"], [("daily", 6, 70), ("hourly", 6, 70)])
    row("ROW-o3", T + ["TAB-overview"], [("day_hour", 12, 60)])
    row("ROW-o4", T + ["TAB-overview"], [("weekday_month", 12, 50)])
    row("ROW-o5", T + ["TAB-overview"], [("cal_heatmap", 12, 50)])
    row("ROW-m1", T + ["TAB-maps"], [("hex", 12, 110)])
    row("ROW-m2", T + ["TAB-maps"], [("heat", 6, 90), ("scatter", 6, 90)])
    row("ROW-f1", T + ["TAB-fleet"], [("roads", 6, 70), ("treemap", 6, 70)])
    row("ROW-f2", T + ["TAB-fleet"], [("models", 4, 80), ("vehicles", 8, 80)])
    row("ROW-f3", T + ["TAB-fleet"], [("drivers", 12, 70)])
    if extra_fleet_row:  # charts on other datasets: not targeted by the native filters
        charts.update(extra_fleet_row)
        row("ROW-f4", T + ["TAB-fleet"], [(key, 12, 60) for key in extra_fleet_row])

    def select_filter(fid, name, column):
        return {"id": fid, "name": name, "filterType": "filter_select", "type": "NATIVE_FILTER",
                "targets": [{"datasetId": ds, "column": {"name": column}}],
                "controlValues": {"enableEmptyFilter": False, "multiSelect": True, "searchAllOptions": False,
                                  "inverseSelection": False, "defaultToFirstItem": False},
                "defaultDataMask": {"extraFormData": {}, "filterState": {}, "ownState": {}},
                "cascadeParentIds": [], "scope": {"rootPath": ["ROOT_ID"], "excluded": []},
                "chartsInScope": [cid for k, cid in charts.items() if k not in (extra_fleet_row or {})], "tabsInScope": list(tabs), "description": ""}

    filters = [select_filter("NATIVE_FILTER-company", "پلیس استان", "company"),
               {"id": "NATIVE_FILTER-time", "name": "تاریخ", "filterType": "filter_time", "type": "NATIVE_FILTER",
                "targets": [{}], "controlValues": {"enableEmptyFilter": False},
                "defaultDataMask": {"extraFormData": {}, "filterState": {}, "ownState": {}},
                "cascadeParentIds": [], "scope": {"rootPath": ["ROOT_ID"],
                                                   "excluded": list((extra_fleet_row or {}).values())},
                "chartsInScope": [cid for k, cid in charts.items() if k not in (extra_fleet_row or {})],
                "tabsInScope": list(tabs), "description": ""},
               select_filter("NATIVE_FILTER-status", "وضعیت", "status"),
               select_filter("NATIVE_FILTER-road", "محور", "location"),
               select_filter("NATIVE_FILTER-model", "مدل خودرو", "vehicle_model")]

    metadata = {
        "refresh_frequency": 0, "color_scheme": "supersetColors", "native_filter_configuration": filters,
        "label_colors": {"بدون خلافی": "#5AC189", "دارای تخلف": "#E04355", "لیست سیاه": "#454E7C",
                         "پلیس راهنمایی و رانندگی استان تهران": "#1FA8C9",
                         "پلیس راهنمایی و رانندگی استان قم": "#FCC700",
                         "راهنمایی و رانندگی کل کشور": "#454E7C"},
        "cross_filters_enabled": True,
    }
    # The font comes from the Superset image itself (see superset/Dockerfile), not from a font CDN:
    # it works on a closed network and under the Content-Security-Policy.
    CSS = """
    @font-face { font-family: 'Vazirmatn'; font-weight: 100 900; font-display: swap;
      src: url('/static/assets/vazirmatn/Vazirmatn-Variable.woff2') format('woff2'); }
    .dashboard, .dashboard-content, .header-title, .chart-header, .dashboard-markdown { font-family: 'Vazirmatn', sans-serif !important; }
    .dashboard-markdown .traffic-intro { direction: rtl; padding: 12px 20px; border-radius: 12px;
      background: linear-gradient(135deg, #0d3b66 0%, #1fa8c9 100%); color: #fff; }
    .dashboard-markdown .traffic-intro h3 { margin: 0 0 6px; font-weight: 800; color: #fff; }
    .dashboard-markdown .traffic-intro p { margin: 0; opacity: .92; line-height: 1.9; }
    .dashboard-component-chart-holder { border-radius: 12px; box-shadow: 0 2px 10px rgba(13, 59, 102, .08); }
    """
    dash_body = {"dashboard_title": title, "slug": slug, "published": True,
                 "position_json": json.dumps(pos), "json_metadata": json.dumps(metadata), "css": CSS}
    dash_id = find("dashboard", "slug", slug)
    if dash_id:
        api("PUT", f"dashboard/{dash_id}", json=dash_body)
    else:
        dash_id = api("POST", "dashboard/", json=dash_body)["id"]
    for cid in charts.values():
        api("PUT", f"chart/{cid}", json={"dashboards": [dash_id]})
    return dash_id, charts


TITLE = "داشبورد پایش سرعت - پلیس راهور"
vehicle_chart = chart("ناوگان ثبت‌شده", "table", {
    "query_mode": "raw", "all_columns": ["plate", "vehicle_model", "vehicle_usage"], "row_limit": 200,
    "server_pagination": False, "order_by_cols": [], "include_search": True,
}, vehicle_ds)
dash_id, _ = build_dashboard(violation_ds, "traffic-fa", TITLE, extra_fleet_row={"fleet": vehicle_chart})
embed_dash_id, _ = build_dashboard(violation_scoped_ds, "traffic-fa-embedded", TITLE + " (تعبیه‌شده)", suffix=" - تعبیه")
embedded = api("POST", f"dashboard/{embed_dash_id}/embedded",
               json={"allowed_domains": EMBED_ORIGINS})["result"]["uuid"]
print("TRAFFIC_EMBEDDED_DASHBOARD_UUID", embedded)

# ---------- company tree from the backup's own user and company tables ----------
from superset.app import create_app  # noqa: E402

app = create_app()
with app.app_context():
    from superset import db, security_manager as sm
    from superset.connectors.sqla.models import SqlaTable, RowLevelSecurityFilter
    from superset.utils.core import RowLevelSecurityFilterType

    table = db.session.get(SqlaTable, violation_ds)
    role = sm.find_role("TrafficCompanyUser") or sm.add_role("TrafficCompanyUser")
    for pv in sm.find_role("Gamma").permissions:
        sm.add_permission_role(role, pv)
    pv = sm.find_permission_view_menu("datasource_access", table.get_perm())
    if pv:
        sm.add_permission_role(role, pv)

    vehicle_table = db.session.get(SqlaTable, vehicle_ds)
    pv = sm.find_permission_view_menu("datasource_access", vehicle_table.get_perm())
    if pv:
        sm.add_permission_role(role, pv)

    # Demo only: logins that match the backup's usernames (password = username), so the
    # company-tree RLS can be tried without Keycloak. Production users come from Keycloak
    # (role superset-traffic) or are created by an admin.
    if env.demo:
        with psycopg2.connect(BI_DATABASE_URI.replace("+psycopg2", "", 1)) as conn, conn.cursor() as cur:
            cur.execute('SELECT "UserName" FROM um_src."User" WHERE NOT "Deleted" AND "Activated"')
            usernames = [row[0] for row in cur.fetchall()]
        for username in usernames:
            if not sm.find_user(username=username):
                sm.add_user(username, "Traffic", username, f"{username}@example.com", role, password=username)

    guest = sm.find_role("EmbedGuest") or sm.add_role("EmbedGuest")
    for pv in sm.find_role("Gamma").permissions:
        sm.add_permission_role(guest, pv)
    for ds_id in (violation_scoped_ds, vehicle_ds):
        pv = sm.find_permission_view_menu("datasource_access", db.session.get(SqlaTable, ds_id).get_perm())
        if pv:
            sm.add_permission_role(guest, pv)

    rls = db.session.query(RowLevelSecurityFilter).filter_by(name="company-tree-by-current-user").one_or_none()
    if not rls:
        rls = RowLevelSecurityFilter(name="company-tree-by-current-user")
        db.session.add(rls)
    rls.filter_type = RowLevelSecurityFilterType.REGULAR
    rls.clause = ("company_id IN (SELECT cc.descendant_id FROM bi.company_closure cc "
                  'JOIN um_src."UserAttribute" ua ON ua."CompanyId" = cc.ancestor_id AND NOT ua."Deleted" '
                  'JOIN um_src."User" u ON u."Id" = ua."UserId" AND NOT u."Deleted" '
                  "WHERE u.\"UserName\" = '{{ current_username() }}')")
    rls.tables = [table]
    rls.roles = [role]
    rls.description = "A user sees their own company and every company below it in the tree"
    db.session.commit()

print("TRAFFIC_BOOTSTRAP_DONE dashboard_id=", dash_id)
