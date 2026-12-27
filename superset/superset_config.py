"""Superset settings for this deployment.

Everything that differs between installations comes from the environment; docs/PRODUCTION.md
lists every variable. Production is the default: without SUPERSET_DEMO=1 Superset refuses to
start until its secrets, its database and its public address are set.

Superset copies only the UPPERCASE names from this file; the lowercase ones are local helpers.
"""
import logging
import sys

import deploy_settings as settings

env = settings.Env()
if env.demo:
    logging.getLogger("superset_config").warning(
        "SUPERSET_DEMO=1: the built-in demo secrets and plain http are accepted. "
        "Never use this mode with real data or on a public address."
    )
# A 404 or a refused login attempt is one log line, not a traceback.
settings.shorten_client_error_logs()

# --- secrets ----------------------------------------------------------------------------------
SECRET_KEY = env.secret("SUPERSET_SECRET_KEY", "change-me-demo-secret-key-please-rotate")
# Only while rotating SUPERSET_SECRET_KEY: `superset re-encrypt-secrets` reads the old key here.
if env.text("SUPERSET_PREVIOUS_SECRET_KEY"):
    PREVIOUS_SECRET_KEY = env.text("SUPERSET_PREVIOUS_SECRET_KEY")
GUEST_TOKEN_JWT_SECRET = env.secret("GUEST_TOKEN_JWT_SECRET", "demo-guest-token-secret")

# --- Superset's own database --------------------------------------------------------------------
SQLALCHEMY_DATABASE_URI = settings.database_uri(env)
threads = env.integer("SERVER_THREADS_AMOUNT", 8, minimum=1, maximum=256)  # same variable as gunicorn_conf.py
SQLALCHEMY_ENGINE_OPTIONS = settings.engine_options(
    SQLALCHEMY_DATABASE_URI, env.integer("DATABASE_POOL_SIZE", threads, minimum=1, maximum=500)
)

# --- Redis: 0 = caches, 1 = rate limits, 2 = sessions --------------------------------------------
redis_url = settings.redis_base_url(env)
day = 24 * 3600
CACHE_CONFIG = settings.redis_cache(redis_url, 0, "superset_", 300)
# The backport adds get_guest_user_attribute() to ExtraCache.regex, so the company list is part
# of the query cache key and the data cache can stay on.
DATA_CACHE_CONFIG = settings.redis_cache(
    redis_url, 0, "superset_data_", env.integer("SUPERSET_CACHE_SECONDS", 300, minimum=1, maximum=30 * day)
)
# Dashboard filter state and chart-builder state live in Redis, not as rows in the metadata database.
FILTER_STATE_CACHE_CONFIG = settings.redis_cache(
    redis_url, 0, "superset_filter_", 90 * day, REFRESH_TIMEOUT_ON_RETRIEVAL=True
)
EXPLORE_FORM_DATA_CACHE_CONFIG = settings.redis_cache(
    redis_url, 0, "superset_explore_", 7 * day, REFRESH_TIMEOUT_ON_RETRIEVAL=True
)

# Counted in Redis, so the limits hold across all gunicorn workers. Both are per client address.
RATELIMIT_ENABLED = True
RATELIMIT_STORAGE_URI = f"{redis_url}/1"
RATELIMIT_APPLICATION = env.rate_limit("SUPERSET_RATE_LIMIT", "50 per second")
AUTH_RATE_LIMITED = True
# Login attempts: the login form (Flask-AppBuilder) and the API login (FLASK_APP_MUTATOR below).
AUTH_RATE_LIMIT = env.rate_limit("SUPERSET_AUTH_RATE_LIMIT", "30 per minute")

# --- public address, cookies, sessions ------------------------------------------------------------
public = settings.public_url(env)
https = public.startswith("https://")
samesite = env.choice("SUPERSET_COOKIE_SAMESITE", "Lax", ["Lax", "None"])
if samesite == "None" and not https:
    env.problems.append("SUPERSET_COOKIE_SAMESITE=None only works over https")
PREFERRED_URL_SCHEME = "https" if https else "http"
SESSION_COOKIE_SECURE = REMEMBER_COOKIE_SECURE = https
SESSION_COOKIE_HTTPONLY = REMEMBER_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = REMEMBER_COOKIE_SAMESITE = samesite
# How long a login lasts. Server-side sessions renew it on every request.
PERMANENT_SESSION_LIFETIME = 3600 * env.integer("SUPERSET_SESSION_HOURS", 12, minimum=1, maximum=744)
if env.flag("SUPERSET_SERVER_SIDE_SESSIONS", True):
    # The cookie holds a random id and the session itself stays in Redis: logging out deletes
    # it there, and nothing about the user (or a Keycloak token) travels in the cookie.
    from redis import Redis

    SESSION_SERVER_SIDE = True
    SESSION_TYPE = "redis"
    SESSION_REDIS = Redis.from_url(
        f"{redis_url}/2", socket_timeout=5, socket_connect_timeout=5, health_check_interval=30
    )
    SESSION_KEY_PREFIX = "superset_session:"
    SESSION_PERMANENT = True

# --- reverse proxy -------------------------------------------------------------------------------
# Number of proxies in front of Superset whose X-Forwarded-For/-Proto/-Host/-Port are trusted.
# Wrong in either direction is unsafe: 0 behind a proxy puts every client in one rate-limit
# bucket and builds http links, 1 without a proxy lets clients forge those headers.
hops = env.integer("SUPERSET_PROXY_HOPS", 0 if env.demo else 1, minimum=0, maximum=5)
ENABLE_PROXY_FIX = hops > 0
PROXY_FIX_CONFIG = {"x_for": hops, "x_proto": hops, "x_host": hops, "x_port": hops, "x_prefix": 0}

# --- browser security headers ----------------------------------------------------------------------
# Sites allowed to show Superset in an iframe. Production: only the ones listed. Demo: any.
embed_origins = env.origins("SUPERSET_EMBED_ORIGINS")
frame_ancestors = embed_origins or (["*"] if env.demo else [])
tile_url = env.text("MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
tile_origin = settings.template_origin(tile_url)
if tile_origin is None:
    env.problems.append("MAP_TILE_URL: expected an address like https://tiles.example.com/{z}/{x}/{y}.png")
report_uri = env.text("SUPERSET_CSP_REPORT_URI")
report_only = env.flag("SUPERSET_CSP_REPORT_ONLY")
if report_only and not report_uri:
    env.problems.append("SUPERSET_CSP_REPORT_ONLY=1 needs SUPERSET_CSP_REPORT_URI (where browsers send the reports)")
TALISMAN_ENABLED = env.flag("TALISMAN_ENABLED", True)
TALISMAN_CONFIG = settings.talisman_config(
    settings.content_security_policy(
        frame_ancestors=frame_ancestors,
        tile_origins=[tile_origin] if tile_origin else [],
        extra=settings.parse_csp_extra(env.text("SUPERSET_CSP_EXTRA"), env.problems),
    ),
    secure_cookies=https,
    samesite=samesite,
    allow_framing=bool(frame_ancestors),
    hsts_seconds=settings.ONE_YEAR if https else 0,
    report_uri=report_uri,
    report_only=report_only,
)
# The map style list in the chart editor offers the one tile server the policy above allows.
DECKGL_BASE_MAP = [[f"tile://{tile_url}", "Map"]]
# The embedded dashboard runs inside Superset's own iframe, so no other site calls the API from a browser.
ENABLE_CORS = False
# The interactive API explorer is a demo convenience.
FAB_API_SWAGGER_UI = env.demo

# --- language, embedding, Jinja --------------------------------------------------------------------
BABEL_DEFAULT_LOCALE = "fa"
LANGUAGES = {
    "fa": {"flag": "ir", "name": "فارسی"},
    "en": {"flag": "us", "name": "English"},
}

FEATURE_FLAGS = {
    "EMBEDDED_SUPERSET": True,
    "ENABLE_TEMPLATE_PROCESSING": True,
}

GUEST_ROLE_NAME = "EmbedGuest"
GUEST_TOKEN_JWT_EXP_SECONDS = 600


# 6.1.0 drops user.attributes and has no macro for them. guest_user_attributes.py
# backports both from Superset master, so the company list stays a real attribute.
def FLASK_APP_MUTATOR(app):  # noqa: N802
    from guest_user_attributes import install
    from superset.extensions import appbuilder

    install()
    settings.tolerant_session_encoder(app)
    settings.end_sessions_at_logout(app)
    settings.limit_api_logins(app, appbuilder.sm.limiter, AUTH_RATE_LIMIT)


def get_guest_user_attribute(attribute_name, default=None, **kwargs):
    # Dataset rendering binds this helper to the query's ExtraCache in the backport.
    from superset.jinja_context import ExtraCache

    return ExtraCache().get_guest_user_attribute(attribute_name, default, **kwargs)


JINJA_CONTEXT_ADDONS = {"get_guest_user_attribute": get_guest_user_attribute}
JALALI = {"sql_min_year": 1400, "sql_max_year": 1410}

# Keycloak login and API tokens. Nothing changes unless KEYCLOAK_URL or
# SUPERSET_ADMIN_API_KEY is set (see keycloak/README.md).
from keycloak_auth import configure as configure_keycloak

try:
    configure_keycloak(globals())
except (RuntimeError, ValueError) as exc:
    env.problems.append(str(exc))

# Stop here, with every problem in one message, before anything is served. Exit code 4 is
# gunicorn's "app failed to load": the server stops instead of restarting workers forever.
try:
    env.check()
except settings.SettingsError as exc:
    print(f"\n{exc}\n", file=sys.stderr)
    raise SystemExit(4) from None

from superset_jalali import init_jalali

init_jalali(globals())
