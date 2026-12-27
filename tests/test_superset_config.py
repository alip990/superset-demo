"""superset/superset_config.py evaluated the way Superset loads it, for the demo and for production.

Needs the `redis` package (the session store is built at load time, without connecting).
"""
import logging
import sys
import types

import deploy_settings
import pytest
from flask import Blueprint, Flask

SECRET = "Zk3-" + "q7Lm" * 11
PRODUCTION = {
    "SUPERSET_SECRET_KEY": SECRET,
    "GUEST_TOKEN_JWT_SECRET": SECRET[::-1],
    "DATABASE_PASSWORD": "a-long-enough-password",
    "SUPERSET_PUBLIC_URL": "https://bi.example.com",
}
KEYCLOAK = {"KEYCLOAK_URL": "https://sso.example.com", "KEYCLOAK_CLIENT_SECRET": "client-secret"}


@pytest.fixture()
def load(load_settings_file, monkeypatch):
    """Returns the config for an environment. load.jalali_calls is what init_jalali() was given."""
    pytest.importorskip("redis")

    def run(env: dict) -> dict:
        run.jalali_calls = []
        monkeypatch.setitem(sys.modules, "superset_jalali", types.SimpleNamespace(
            init_jalali=lambda config: run.jalali_calls.append(set(config))))
        return load_settings_file("superset_config.py", env)

    return run


def refused(load, capsys, env) -> str:
    """The message of a start that was refused."""
    with pytest.raises(SystemExit) as stop:
        load(env)
    assert stop.value.code == 4  # gunicorn's "app failed to load": it stops instead of retrying
    return capsys.readouterr().err


# --- production -----------------------------------------------------------------------------

def test_production_without_settings_names_everything_that_is_missing(load, capsys):
    message = refused(load, capsys, {})
    for expected in ("SUPERSET_SECRET_KEY is not set", "GUEST_TOKEN_JWT_SECRET is not set",
                     "DATABASE_PASSWORD is not set", "SUPERSET_PUBLIC_URL is not set"):
        assert expected in message
    assert message.count("\n  - ") == 4


def test_the_demo_values_are_refused_in_production(load, capsys):
    message = refused(load, capsys, {
        "SUPERSET_SECRET_KEY": "change-me-demo-secret-key-please-rotate",
        "GUEST_TOKEN_JWT_SECRET": "demo-guest-token-secret",
        "DATABASE_PASSWORD": "postgres",
        "SUPERSET_PUBLIC_URL": "http://localhost:8088",
    })
    assert message.count("is a published demo value") == 3
    assert "SUPERSET_PUBLIC_URL must start with https://" in message


def test_production(load):
    config = load(PRODUCTION)
    assert config["SECRET_KEY"] == SECRET and config["GUEST_TOKEN_JWT_SECRET"] == SECRET[::-1]
    assert config["SQLALCHEMY_DATABASE_URI"] == "postgresql+psycopg2://superset:a-long-enough-password@db:5432/superset"
    assert config["SQLALCHEMY_ENGINE_OPTIONS"]["pool_size"] == 8
    assert "PREVIOUS_SECRET_KEY" not in config

    # cookies and sessions
    assert config["SESSION_COOKIE_SECURE"] is True and config["SESSION_COOKIE_HTTPONLY"] is True
    assert config["SESSION_COOKIE_SAMESITE"] == "Lax" and config["PREFERRED_URL_SCHEME"] == "https"
    assert config["PERMANENT_SESSION_LIFETIME"] == 12 * 3600
    assert config["SESSION_SERVER_SIDE"] is True and config["SESSION_TYPE"] == "redis"
    assert config["SESSION_REDIS"].connection_pool.connection_kwargs["db"] == 2

    # Redis: 0 caches, 1 rate limits, 2 sessions
    for name in ("CACHE_CONFIG", "DATA_CACHE_CONFIG", "FILTER_STATE_CACHE_CONFIG", "EXPLORE_FORM_DATA_CACHE_CONFIG"):
        assert config[name]["CACHE_TYPE"] == "RedisCache"
        assert config[name]["CACHE_REDIS_URL"] == "redis://redis:6379/0"
    assert len({config[name]["CACHE_KEY_PREFIX"] for name in config if name.endswith("CACHE_CONFIG")}) == 4
    assert config["RATELIMIT_ENABLED"] is True and config["RATELIMIT_STORAGE_URI"] == "redis://redis:6379/1"
    assert config["RATELIMIT_APPLICATION"] == "50 per second" and config["AUTH_RATE_LIMIT"] == "30 per minute"

    # one reverse proxy, nobody may embed, https-only
    assert config["ENABLE_PROXY_FIX"] is True
    assert config["PROXY_FIX_CONFIG"] == {"x_for": 1, "x_proto": 1, "x_host": 1, "x_port": 1, "x_prefix": 0}
    talisman = config["TALISMAN_CONFIG"]
    assert config["TALISMAN_ENABLED"] is True
    assert talisman["content_security_policy"]["frame-ancestors"] == ["'self'"]
    assert talisman["frame_options"] == "SAMEORIGIN"
    assert talisman["strict_transport_security"] is True and talisman["session_cookie_secure"] is True
    assert "https://tile.openstreetmap.org" in talisman["content_security_policy"]["img-src"]

    assert config["ENABLE_CORS"] is False and config["FAB_API_SWAGGER_UI"] is False
    assert "AUTH_TYPE" not in config  # Superset's own login unless Keycloak is set
    assert config["FEATURE_FLAGS"]["EMBEDDED_SUPERSET"] is True and config["GUEST_ROLE_NAME"] == "EmbedGuest"


def test_jalali_is_initialised_last_and_only_when_the_settings_are_good(load, capsys, superset_stubs):
    load({**PRODUCTION, **KEYCLOAK})
    assert len(load.jalali_calls) == 1
    assert {"TALISMAN_CONFIG", "JALALI", "AUTH_TYPE", "FLASK_APP_MUTATOR"} <= load.jalali_calls[0]

    refused(load, capsys, {})
    assert load.jalali_calls == []


def test_embedding_sites(load):
    config = load({**PRODUCTION, "SUPERSET_EMBED_ORIGINS": "https://app.example.com, https://portal.example.com/"})
    talisman = config["TALISMAN_CONFIG"]
    assert talisman["content_security_policy"]["frame-ancestors"] == [
        "'self'", "https://app.example.com", "https://portal.example.com"]
    assert talisman["frame_options"] is None


def test_own_tile_server(load):
    config = load({**PRODUCTION, "MAP_TILE_URL": "https://{s}.tiles.example.com/{z}/{x}/{y}.png"})
    policy = config["TALISMAN_CONFIG"]["content_security_policy"]
    assert "https://*.tiles.example.com" in policy["img-src"] and "https://*.tiles.example.com" in policy["connect-src"]
    assert not any("openstreetmap" in source for source in policy["img-src"])
    assert config["DECKGL_BASE_MAP"] == [["tile://https://{s}.tiles.example.com/{z}/{x}/{y}.png", "Map"]]


def test_tuning(load):
    config = load({**PRODUCTION, "SERVER_THREADS_AMOUNT": "16", "SUPERSET_CACHE_SECONDS": "900",
                   "SUPERSET_SESSION_HOURS": "2", "SUPERSET_PROXY_HOPS": "2", "REDIS_URL": "redis://:pw@cache:6380",
                   "SUPERSET_RATE_LIMIT": "100 per second", "SUPERSET_AUTH_RATE_LIMIT": "10 per minute",
                   "SUPERSET_PREVIOUS_SECRET_KEY": "the-old-key", "SUPERSET_CSP_EXTRA": "img-src https://cdn.example.com"})
    assert config["SQLALCHEMY_ENGINE_OPTIONS"]["pool_size"] == 16
    assert config["DATA_CACHE_CONFIG"]["CACHE_DEFAULT_TIMEOUT"] == 900
    assert config["PERMANENT_SESSION_LIFETIME"] == 2 * 3600
    assert config["PROXY_FIX_CONFIG"]["x_for"] == 2
    assert config["RATELIMIT_STORAGE_URI"] == "redis://:pw@cache:6380/1"
    assert config["CACHE_CONFIG"]["CACHE_REDIS_URL"] == "redis://:pw@cache:6380/0"
    assert config["RATELIMIT_APPLICATION"] == "100 per second" and config["AUTH_RATE_LIMIT"] == "10 per minute"
    assert config["PREVIOUS_SECRET_KEY"] == "the-old-key"
    assert "https://cdn.example.com" in config["TALISMAN_CONFIG"]["content_security_policy"]["img-src"]

    config = load({**PRODUCTION, "SERVER_THREADS_AMOUNT": "16", "DATABASE_POOL_SIZE": "4", "SUPERSET_PROXY_HOPS": "0"})
    assert config["SQLALCHEMY_ENGINE_OPTIONS"]["pool_size"] == 4
    assert config["ENABLE_PROXY_FIX"] is False


def test_cookie_sessions_can_still_be_chosen(load):
    config = load({**PRODUCTION, "SUPERSET_SERVER_SIDE_SESSIONS": "0"})
    assert "SESSION_SERVER_SIDE" not in config and "SESSION_TYPE" not in config


def test_cross_site_cookies_need_https(load, capsys):
    config = load({**PRODUCTION, "SUPERSET_COOKIE_SAMESITE": "none"})
    assert config["SESSION_COOKIE_SAMESITE"] == "None"
    assert config["TALISMAN_CONFIG"]["session_cookie_samesite"] == "None"
    message = refused(load, capsys, {"SUPERSET_DEMO": "1", "SUPERSET_COOKIE_SAMESITE": "None"})
    assert "SUPERSET_COOKIE_SAMESITE=None only works over https" in message


def test_report_only_policy(load, capsys):
    message = refused(load, capsys, {**PRODUCTION, "SUPERSET_CSP_REPORT_ONLY": "1"})
    assert "SUPERSET_CSP_REPORT_ONLY=1 needs SUPERSET_CSP_REPORT_URI" in message
    config = load({**PRODUCTION, "SUPERSET_CSP_REPORT_ONLY": "1",
                   "SUPERSET_CSP_REPORT_URI": "https://reports.example.com/csp"})
    assert config["TALISMAN_CONFIG"]["content_security_policy_report_only"] is True


def test_several_mistakes_are_reported_together(load, capsys):
    env = {**PRODUCTION, "SUPERSET_PROXY_HOPS": "many", "SUPERSET_AUTH_RATE_LIMIT": "fast",
           "SUPERSET_EMBED_ORIGINS": "app.example.com", "MAP_TILE_URL": "tiles", "REDIS_URL": "http://cache",
           "KEYCLOAK_URL": "http://sso.example.com", "KEYCLOAK_CLIENT_SECRET": "x"}
    del env["SUPERSET_SECRET_KEY"]
    message = refused(load, capsys, env)
    for expected in ("SUPERSET_SECRET_KEY is not set", "SUPERSET_PROXY_HOPS:", "SUPERSET_AUTH_RATE_LIMIT:",
                     "SUPERSET_EMBED_ORIGINS:", "MAP_TILE_URL:", "REDIS_URL:", "KEYCLOAK_URL must start with https://"):
        assert expected in message
    assert "docs/PRODUCTION.md" in message


# --- Keycloak ---------------------------------------------------------------------------------

def test_keycloak_in_production(load, superset_stubs):
    config = load({**PRODUCTION, **KEYCLOAK})
    assert config["AUTH_TYPE"] == 4  # AUTH_OAUTH in the stub
    assert config["OAUTH_PROVIDERS"][0]["remote_app"]["client_secret"] == "client-secret"
    assert config["CUSTOM_SECURITY_MANAGER"].keycloak_settings.password_login is False


# --- demo --------------------------------------------------------------------------------------

def test_demo(load):
    config = load({"SUPERSET_DEMO": "1"})
    assert config["SECRET_KEY"] == "change-me-demo-secret-key-please-rotate"
    assert config["SQLALCHEMY_DATABASE_URI"] == "postgresql+psycopg2://postgres:postgres@db:5432/superset"
    assert config["SESSION_COOKIE_SECURE"] is False and config["PREFERRED_URL_SCHEME"] == "http"
    assert config["ENABLE_PROXY_FIX"] is False and config["FAB_API_SWAGGER_UI"] is True
    talisman = config["TALISMAN_CONFIG"]
    assert talisman["content_security_policy"]["frame-ancestors"] == ["'self'", "*"]
    assert talisman["frame_options"] is None and talisman["strict_transport_security"] is False
    # The same protections as production otherwise, so the demo and the tests exercise them.
    assert config["TALISMAN_ENABLED"] is True and config["RATELIMIT_ENABLED"] is True
    assert config["SESSION_SERVER_SIDE"] is True
    assert len(load.jalali_calls) == 1


def test_demo_with_its_own_address(load):
    config = load({"SUPERSET_DEMO": "1", "SUPERSET_PUBLIC_URL": "http://192.0.2.10:8088",
                   "SUPERSET_EMBED_ORIGINS": "http://192.0.2.10:8090"})
    assert config["TALISMAN_CONFIG"]["content_security_policy"]["frame-ancestors"] == ["'self'", "http://192.0.2.10:8090"]


def test_client_errors_are_logged_without_a_traceback(load):
    logger = logging.getLogger("superset.views.error_handling")
    before = list(logger.filters)
    try:
        logger.filters[:] = []
        load({"SUPERSET_DEMO": "1"})
        assert [type(item) for item in logger.filters] == [deploy_settings.ClientErrorsOnOneLine]
    finally:
        logger.filters[:] = before


# --- what runs once the app exists ----------------------------------------------------------------

def test_app_mutator(load, monkeypatch):
    config = load(PRODUCTION)
    installed, limits = [], []

    class Limiter:
        def limit(self, rate, methods=None):
            return lambda blueprint: limits.append((rate, methods, blueprint.name))

    monkeypatch.setitem(sys.modules, "guest_user_attributes",
                        types.SimpleNamespace(install=lambda: installed.append(True)))
    monkeypatch.setitem(sys.modules, "superset.extensions", types.SimpleNamespace(
        appbuilder=types.SimpleNamespace(sm=types.SimpleNamespace(limiter=Limiter()))))
    app = Flask(__name__)
    app.register_blueprint(Blueprint("SecurityApi", __name__, url_prefix="/api/v1/security"))
    config["FLASK_APP_MUTATOR"](app)
    assert installed == [True]
    assert limits == [("30 per minute", ["POST"], "SecurityApi")]
