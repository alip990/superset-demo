"""Unit tests for superset/deploy_settings.py, the rules every deployment setting goes through."""
import logging
import sys

import deploy_settings as ds
import pytest
from flask import Blueprint, Flask

GOOD_SECRET = "Zk3-" + "q7Lm" * 11  # 48 characters, not a published value


def production(**values):
    return ds.Env(values)


def demo(**values):
    return ds.Env({"SUPERSET_DEMO": "1", **values})


# --- reading values ------------------------------------------------------------------------

def test_empty_counts_as_not_set_and_spaces_are_trimmed():
    env = ds.Env({"A": "", "B": "  x  "})
    assert env.text("A", "fallback") == "fallback"
    assert env.text("B") == "x"
    assert env.text("MISSING") == ""


def test_secret_file_wins_over_the_plain_variable(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("from-file\n")
    env = ds.Env({"A": "from-variable", "A_FILE": str(secret)})
    assert env.text("A") == "from-file" and env.problems == []


def test_unreadable_secret_file_is_reported(tmp_path):
    env = ds.Env({"A_FILE": str(tmp_path / "missing")})
    assert env.text("A", "fallback") == "fallback"
    assert len(env.problems) == 1 and env.problems[0].startswith("A_FILE: cannot read")


@pytest.mark.parametrize("raw, expected", [("1", True), ("TRUE", True), ("yes", True), ("on", True),
                                           ("0", False), ("false", False), ("No", False), ("off", False)])
def test_flag_values(raw, expected):
    env = ds.Env({"F": raw})
    assert env.flag("F", not expected) is expected and env.problems == []


def test_flag_default_and_bad_value():
    env = ds.Env({"F": "maybe"})
    assert env.flag("MISSING", True) is True
    assert env.flag("F", True) is True
    assert env.problems == ["F: expected 1 or 0 (also true/false, yes/no, on/off), got 'maybe'"]


def test_integer_limits():
    env = ds.Env({"OK": "12", "WORD": "many", "LOW": "0", "HIGH": "99"})
    assert env.integer("OK", 5, minimum=1, maximum=50) == 12
    assert env.integer("MISSING", 5) == 5
    assert env.integer("WORD", 5) == 5
    assert env.integer("LOW", 5, minimum=1) == 5
    assert env.integer("HIGH", 5, maximum=50) == 5
    assert [problem.split(":")[0] for problem in env.problems] == ["WORD", "LOW", "HIGH"]


def test_choice_ignores_case():
    env = ds.Env({"C": "none", "D": "strict"})
    assert env.choice("C", "Lax", ["Lax", "None"]) == "None"
    assert env.choice("D", "Lax", ["Lax", "None"]) == "Lax"
    assert env.problems == ["D: expected one of Lax, None, got 'strict'"]


def test_origins_are_normalised_and_checked():
    env = ds.Env({"O": "https://app.example.com/, http://localhost:8090 https://app.example.com",
                  "BAD": "app.example.com https://x.example.com/path"})
    assert env.origins("O") == ["https://app.example.com", "http://localhost:8090"]
    assert env.origins("BAD") == [] and len(env.problems) == 2
    assert env.origins("MISSING") == []


@pytest.mark.parametrize("raw", ["30 per minute", "50/second", "1000 per 5 minutes", "5 per second; 100 per hour"])
def test_rate_limits_that_are_accepted(raw):
    env = ds.Env({"R": raw})
    assert env.rate_limit("R", "1 per day") == ";".join(part.strip() for part in raw.split(";"))
    assert env.problems == []


@pytest.mark.parametrize("raw", ["fast", "30", "30 per fortnight", "per minute"])
def test_rate_limits_that_are_refused(raw):
    env = ds.Env({"R": raw})
    assert env.rate_limit("R", "1 per day") == "1 per day"
    assert len(env.problems) == 1 and env.problems[0].startswith("R: expected a limit")


# --- secrets ----------------------------------------------------------------------------------

def test_production_needs_every_secret():
    env = production()
    assert env.secret("KEY", "demo-value") == ""
    assert env.problems == ["KEY is not set"]


def test_production_refuses_short_and_published_secrets():
    env = production(SHORT="abc", PUBLISHED="change-me-demo-secret-key-please-rotate", GOOD=GOOD_SECRET)
    env.secret("SHORT")
    env.secret("PUBLISHED")
    assert env.secret("GOOD") == GOOD_SECRET
    assert env.problems == ["SHORT is too short (3 characters, need 32 or more)",
                            "PUBLISHED is a published demo value; generate a private one"]


def test_every_secret_shipped_in_this_repository_is_known_as_published():
    for value in ("change-me-demo-secret-key-please-rotate", "demo-guest-token-secret", "postgres", "admin",
                  "bi_reader", "host-app-demo"):
        assert value in ds.KNOWN_PUBLIC_VALUES


def test_demo_falls_back_to_the_published_value():
    env = demo(SET="abc")
    assert env.demo is True
    assert env.secret("KEY", "demo-value") == "demo-value"
    assert env.secret("SET", "demo-value") == "abc"
    assert env.problems == []


def test_demo_still_needs_secrets_that_have_no_demo_value():
    env = demo()
    assert env.secret("KEY") == "" and env.problems == ["KEY is not set"]


def test_check_reports_everything_once():
    env = production()
    env.check()  # nothing wrong yet
    env.problems += ["first", "second", "first"]
    with pytest.raises(ds.SettingsError) as error:
        env.check("Cannot go on")
    message = str(error.value)
    assert message.startswith("Cannot go on:\n  - first\n  - second\n")
    assert message.count("first") == 1 and "SUPERSET_DEMO=1" in message


# --- addresses --------------------------------------------------------------------------------

@pytest.mark.parametrize("value, origin", [
    ("https://app.example.com", "https://app.example.com"),
    ("https://app.example.com/", "https://app.example.com"),
    ("http://localhost:8090", "http://localhost:8090"),
    ("app.example.com", None),
    ("ftp://app.example.com", None),
    ("https://app.example.com/page", None),
    ("https://user:pw@app.example.com", None),
    ("https://app.example.com?x=1", None),
])
def test_as_origin(value, origin):
    assert ds.as_origin(value) == origin


def test_template_origin():
    assert ds.template_origin("https://tile.openstreetmap.org/{z}/{x}/{y}.png") == "https://tile.openstreetmap.org"
    assert ds.template_origin("https://{s}.tiles.example.com/{z}/{x}/{y}.png") == "https://*.tiles.example.com"
    assert ds.template_origin("tiles/{z}/{x}/{y}.png") is None


def test_public_url_in_the_demo():
    assert ds.public_url(demo()) == "http://localhost:8088"
    assert ds.public_url(demo(SUPERSET_PUBLIC_URL="http://192.0.2.10:8088/")) == "http://192.0.2.10:8088"


def test_public_url_is_required_and_https_in_production():
    env = production()
    assert ds.public_url(env) == "" and "SUPERSET_PUBLIC_URL is not set" in env.problems[0]

    env = production(SUPERSET_PUBLIC_URL="http://bi.example.com")
    ds.public_url(env)
    assert len(env.problems) == 1 and "must start with https://" in env.problems[0]

    env = production(SUPERSET_PUBLIC_URL="https://bi.example.com/superset")
    assert ds.public_url(env) == "" and "no path" in env.problems[0]

    env = production(SUPERSET_PUBLIC_URL="https://bi.example.com/")
    assert ds.public_url(env) == "https://bi.example.com" and env.problems == []


def test_plain_http_can_be_allowed_on_a_closed_network():
    env = production(SUPERSET_PUBLIC_URL="http://bi.internal", SUPERSET_ALLOW_INSECURE_HTTP="1")
    assert ds.public_url(env) == "http://bi.internal" and env.problems == []


# --- databases and Redis ------------------------------------------------------------------------

def test_database_uri_in_the_demo():
    assert ds.database_uri(demo()) == "postgresql+psycopg2://postgres:postgres@db:5432/superset"


def test_database_uri_escapes_the_password():
    env = production(DATABASE_PASSWORD="p@ss:w/rd#1%x", DATABASE_HOST="pg.internal", DATABASE_PORT="6432",
                     DATABASE_NAME="bi meta", DATABASE_SSLMODE="require")
    assert ds.database_uri(env) == ("postgresql+psycopg2://superset:p%40ss%3Aw%2Frd%231%25x@pg.internal:6432/"
                                    "bi%20meta?sslmode=require")
    assert env.problems == []


def test_database_password_rules_in_production():
    env = production()
    ds.database_uri(env)
    assert env.problems == ["DATABASE_PASSWORD is not set"]

    env = production(DATABASE_PASSWORD="postgres")
    ds.database_uri(env)
    assert env.problems == ["DATABASE_PASSWORD is a published demo value; generate a private one"]

    env = production(DATABASE_PASSWORD="elevenchars")
    ds.database_uri(env)
    assert env.problems == ["DATABASE_PASSWORD is too short (11 characters, need 12 or more)"]


def test_a_full_database_uri_is_used_as_is():
    env = production(SUPERSET_DATABASE_URI="postgresql+psycopg2://u:p@h/d", DATABASE_PASSWORD="ignored")
    assert ds.database_uri(env) == "postgresql+psycopg2://u:p@h/d" and env.problems == []


def test_bad_database_settings_are_reported():
    env = production(DATABASE_PASSWORD=GOOD_SECRET, DATABASE_PORT="abc", DATABASE_SSLMODE="always")
    ds.database_uri(env)
    assert [problem.split(":")[0] for problem in env.problems] == ["DATABASE_PORT", "DATABASE_SSLMODE"]


def test_engine_options():
    assert ds.engine_options("sqlite:////tmp/superset.db", 8) == {}
    options = ds.engine_options("postgresql+psycopg2://u:p@h/d", 16)
    assert options["pool_size"] == 16 and options["pool_pre_ping"] is True and options["max_overflow"] == 5
    assert options["connect_args"] == {"connect_timeout": 10, "application_name": "superset"}
    assert "connect_args" not in ds.engine_options("mysql://u:p@h/d", 8)


def test_redis_base_url():
    assert ds.redis_base_url(production()) == "redis://redis:6379"
    assert ds.redis_base_url(production(REDIS_URL="redis://:pw@cache:6380/3")) == "redis://:pw@cache:6380"
    assert ds.redis_base_url(production(REDIS_URL="rediss://cache.internal:6380/")) == "rediss://cache.internal:6380"


def test_bad_redis_url_is_reported_without_showing_it():
    env = production(REDIS_URL="http://:hunter2@cache:6379")
    assert ds.redis_base_url(env) == "redis://redis:6379"
    env2 = production(REDIS_URL="redis://:hunter2@cache:6379/a/b")
    ds.redis_base_url(env2)
    for problem in env.problems + env2.problems:
        assert problem.startswith("REDIS_URL:") and "hunter2" not in problem
    assert len(env.problems) == 1 and len(env2.problems) == 1


def test_redis_cache():
    assert ds.redis_cache("redis://r:6379", 0, "superset_filter_", 60, REFRESH_TIMEOUT_ON_RETRIEVAL=True) == {
        "CACHE_TYPE": "RedisCache", "CACHE_DEFAULT_TIMEOUT": 60, "CACHE_KEY_PREFIX": "superset_filter_",
        "CACHE_REDIS_URL": "redis://r:6379/0", "REFRESH_TIMEOUT_ON_RETRIEVAL": True,
    }


# --- Content-Security-Policy and the other browser headers ---------------------------------------

def test_default_policy_names_no_other_site():
    policy = ds.content_security_policy()
    assert policy["default-src"] == ["'self'"] and policy["object-src"] == ["'none'"]
    assert policy["frame-ancestors"] == ["'self'"]
    assert policy["script-src"] == ["'self'", "'strict-dynamic'"]
    assert not any("//" in source for sources in policy.values() for source in sources)


def test_policy_additions():
    policy = ds.content_security_policy(
        frame_ancestors=["https://app.example.com", "https://app.example.com"],
        tile_origins=["https://tile.example.com"],
        extra={"img-src": ["https://cdn.example.com", "data:"], "form-action": ["'self'"]},
    )
    assert policy["frame-ancestors"] == ["'self'", "https://app.example.com"]
    assert policy["img-src"] == ["'self'", "blob:", "data:", "https://tile.example.com", "https://cdn.example.com"]
    assert policy["connect-src"] == ["'self'", "https://tile.example.com"]
    assert policy["form-action"] == ["'self'"]


def test_parse_csp_extra():
    problems = []
    extra = ds.parse_csp_extra("img-src https://a.example; connect-src https://b.example wss://c.example;", problems)
    assert extra == {"img-src": ["https://a.example"], "connect-src": ["https://b.example", "wss://c.example"]}
    assert problems == []
    assert ds.parse_csp_extra("", problems) == {}

    assert ds.parse_csp_extra("sandbox allow-scripts; img-src", problems) == {}
    assert len(problems) == 2 and all(problem.startswith("SUPERSET_CSP_EXTRA:") for problem in problems)


def test_talisman_settings():
    policy = ds.content_security_policy()
    config = ds.talisman_config(policy, secure_cookies=True, samesite="Lax", allow_framing=False)
    assert config["frame_options"] == "SAMEORIGIN" and config["force_https"] is False
    assert config["session_cookie_secure"] is True and config["session_cookie_samesite"] == "Lax"
    assert config["strict_transport_security"] is True
    assert config["strict_transport_security_max_age"] == 365 * 24 * 3600
    assert config["content_security_policy_report_only"] is False
    assert config["content_security_policy"] == policy and config["content_security_policy"] is not policy

    framed = ds.talisman_config(policy, secure_cookies=False, samesite="Lax", allow_framing=True, hsts_seconds=0)
    assert framed["frame_options"] is None and framed["strict_transport_security"] is False


def test_report_only_needs_somewhere_to_report_to():
    policy = ds.content_security_policy()
    alone = ds.talisman_config(policy, secure_cookies=True, samesite="Lax", allow_framing=False, report_only=True)
    assert alone["content_security_policy_report_only"] is False
    assert alone["content_security_policy_report_uri"] is None
    both = ds.talisman_config(policy, secure_cookies=True, samesite="Lax", allow_framing=False, report_only=True,
                              report_uri="https://reports.example.com/csp")
    assert both["content_security_policy_report_only"] is True
    assert both["content_security_policy_report_uri"] == "https://reports.example.com/csp"


def headers_from_talisman(config, base_url="https://bi.example.com"):
    """What a browser receives, using the same library Superset uses (flask-talisman)."""
    flask_talisman = pytest.importorskip("flask_talisman")
    app = Flask(__name__)

    @app.get("/")
    def index():
        return "ok"

    flask_talisman.Talisman().init_app(app, **config)
    return app.test_client().get("/", base_url=base_url).headers


def test_headers_for_production():
    policy = ds.content_security_policy(frame_ancestors=["https://app.example.com"])
    headers = headers_from_talisman(
        ds.talisman_config(policy, secure_cookies=True, samesite="Lax", allow_framing=True))
    csp = headers["Content-Security-Policy"]
    assert "frame-ancestors 'self' https://app.example.com" in csp
    assert "script-src 'self' 'strict-dynamic' 'nonce-" in csp
    assert "object-src 'none'" in csp and "default-src 'self'" in csp
    assert headers["Strict-Transport-Security"] == "max-age=31536000"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "X-Frame-Options" not in headers  # frame-ancestors lists who may embed


def test_headers_without_embedding_and_without_https():
    policy = ds.content_security_policy()
    headers = headers_from_talisman(
        ds.talisman_config(policy, secure_cookies=False, samesite="Lax", allow_framing=False, hsts_seconds=0),
        base_url="http://localhost:8088")
    assert headers["X-Frame-Options"] == "SAMEORIGIN"
    assert "Strict-Transport-Security" not in headers
    assert "frame-ancestors 'self';" in headers["Content-Security-Policy"] + ";"


def test_headers_in_report_only_mode():
    policy = ds.content_security_policy()
    headers = headers_from_talisman(ds.talisman_config(
        policy, secure_cookies=True, samesite="Lax", allow_framing=False, report_only=True,
        report_uri="https://reports.example.com/csp"))
    assert "Content-Security-Policy" not in headers
    assert "report-uri https://reports.example.com/csp" in headers["Content-Security-Policy-Report-Only"]


# --- pieces applied to the running app -----------------------------------------------------------

class LazyText:
    """Like flask_babel.LazyString: not a str, but turns into one."""

    def __str__(self):
        return "saved"


def server_side_session_app():
    flask_session = pytest.importorskip("flask_session")
    redis = pytest.importorskip("redis")
    app = Flask(__name__)
    # Nothing connects: the client only opens a connection when a session is read or written.
    app.config.update(SESSION_SERVER_SIDE=True, SESSION_TYPE="redis",
                      SESSION_REDIS=redis.Redis.from_url("redis://127.0.0.1:1/2"))
    flask_session.Session(app)
    return app


def test_server_side_sessions_accept_lazy_strings():
    app = server_side_session_app()
    serializer = app.session_interface.serializer
    session = {"_flashes": [("info", LazyText())], "_user_id": "1", "_fresh": True}
    with pytest.raises(Exception):  # what Flask-AppBuilder's "saved" message ran into
        serializer.encode(session)
    ds.tolerant_session_encoder(app)
    assert serializer.decode(serializer.encode(session)) == {
        "_flashes": [["info", "saved"]], "_user_id": "1", "_fresh": True}


def test_cookie_sessions_are_left_alone():
    app = Flask(__name__)
    before = app.session_interface, dict(vars(app.session_interface))
    ds.tolerant_session_encoder(app)
    ds.end_sessions_at_logout(app)
    assert (app.session_interface, vars(app.session_interface)) == before


# --- logging out with server-side sessions ------------------------------------------------------

def memory_redis():
    redis = pytest.importorskip("redis")

    class MemoryRedis(redis.Redis):
        """What the sessions use of Redis, kept in a dict: GET, SET (with its XX option), EXPIRE and DEL."""

        def __init__(self):
            super().__init__()  # opens no connection
            self.kept, self.written = {}, 0

        def get(self, name):
            return self.kept.get(name)

        def set(self, name, value, ex=None, xx=False, **options):
            if xx and name not in self.kept:
                return None
            self.kept[name] = value
            self.written += 1
            return True

        def expire(self, name, time, **options):
            return name in self.kept

        def delete(self, *names):
            return sum(self.kept.pop(name, None) is not None for name in names)

    return MemoryRedis()


def app_with_logins(protected=True):
    """flask-session and Flask-Login, set up the way Superset has them."""
    flask_session = pytest.importorskip("flask_session")
    flask_login = pytest.importorskip("flask_login")
    from flask import request, session

    store = memory_redis()
    app = Flask(__name__)
    app.config.update(SECRET_KEY="t", SESSION_SERVER_SIDE=True, SESSION_TYPE="redis", SESSION_REDIS=store,
                      SESSION_KEY_PREFIX="superset_session:", SESSION_PERMANENT=True)
    flask_session.Session(app)
    logins = flask_login.LoginManager(app)

    class User(flask_login.UserMixin):
        id = "7"

    logins.user_loader(lambda user_id: User())

    @app.get("/visit")
    def visit():
        session["csrf_token"] = "c"  # Superset keeps more than the login in the session
        return "welcome"

    @app.get("/in")
    def sign_in():
        session["csrf_token"] = "c"
        flask_login.login_user(User(), remember=bool(request.args.get("remember")))
        return "in"

    @app.get("/out")
    def sign_out():
        flask_login.logout_user()
        return "out"

    @app.get("/me")
    def me():
        return "7" if flask_login.current_user.is_authenticated else "nobody"

    if protected:
        ds.end_sessions_at_logout(app)
    return app, store


def who_is(app, cookie):
    """Whoever sends this session cookie, from a browser that has nothing else."""
    replay = app.test_client()
    replay.set_cookie("session", cookie)
    return replay.get("/me").text


def while_a_request_is_running(app, cookie, meanwhile):
    """A request of that session starts, `meanwhile` happens, then the request ends."""
    running = app.test_request_context("/me", headers={"Cookie": f"session={cookie}"})
    running.push()  # the request has read the session as it is now
    try:
        meanwhile()
        app.process_response(app.response_class("done"))  # the request ends and saves the session it read
    finally:
        running.pop()


def logout_while_a_request_is_running(protected, changes_the_session=False):
    """Returns who the old cookie is once that request has ended."""
    from flask import session

    app, store = app_with_logins(protected)
    browser = app.test_client()
    browser.get("/in")
    cookie = browser.get_cookie("session").value

    def meanwhile():
        browser.get("/out")
        if changes_the_session:
            session["seen"] = True  # the running request's own session

    while_a_request_is_running(app, cookie, meanwhile)
    return who_is(app, cookie)


def test_flask_session_alone_lets_a_running_request_undo_the_logout():
    assert logout_while_a_request_is_running(protected=False) == "7"  # the reason for end_sessions_at_logout


@pytest.mark.parametrize("changes_the_session", [False, True])
def test_a_running_request_cannot_undo_the_logout(changes_the_session):
    assert logout_while_a_request_is_running(True, changes_the_session) == "nobody"


def test_logging_out_deletes_the_session_and_the_cookie():
    app, store = app_with_logins()
    browser = app.test_client()
    browser.get("/in")
    cookie = browser.get_cookie("session").value
    assert list(store.kept) == [f"superset_session:{cookie}"] and who_is(app, cookie) == "7"

    browser.get("/out")
    assert store.kept == {} and browser.get_cookie("session") is None
    assert who_is(app, cookie) == "nobody" and store.kept == {}


def test_sessions_work_as_before_apart_from_that():
    app, store = app_with_logins()
    browser, other = app.test_client(), app.test_client()
    assert browser.get("/me").text == "nobody" and store.kept == {}  # a visitor who keeps nothing is not stored
    browser.get("/in")
    other.get("/in")
    assert browser.get("/me").text == "7" and other.get("/me").text == "7" and len(store.kept) == 2
    assert browser.get_cookie("session").value != other.get_cookie("session").value

    browser.get("/out")  # ends this browser's session only
    assert browser.get("/me").text == "nobody" and other.get("/me").text == "7" and len(store.kept) == 1
    browser.get("/in")  # and signing in again starts a new one
    assert browser.get("/me").text == "7" and len(store.kept) == 2


def test_a_running_request_cannot_undo_a_login_either():
    app, store = app_with_logins()
    browser = app.test_client()
    browser.get("/visit")
    cookie = browser.get_cookie("session").value
    while_a_request_is_running(app, cookie, lambda: browser.get("/in"))
    assert browser.get_cookie("session").value == cookie and browser.get("/me").text == "7"


@pytest.mark.parametrize("changes_the_session", [False, True])
def test_a_session_that_expired_meanwhile_is_not_written_again(changes_the_session):
    from flask import session

    app, store = app_with_logins()
    browser = app.test_client()
    browser.get("/in")
    cookie = browser.get_cookie("session").value

    def meanwhile():
        store.kept.clear()  # Redis dropped the key: its time was up
        if changes_the_session:
            session["seen"] = True

    while_a_request_is_running(app, cookie, meanwhile)
    assert store.kept == {} and who_is(app, cookie) == "nobody"


def test_an_unchanged_session_is_kept_alive_without_being_written_again():
    app, store = app_with_logins()
    browser = app.test_client()
    browser.get("/in")
    written = store.written
    assert [browser.get("/me").text for _ in range(3)] == ["7", "7", "7"]
    assert store.written == written
    browser.get("/visit")  # this one changes the session
    assert store.written == written + 1 and browser.get("/me").text == "7"


def test_logging_out_still_drops_the_remember_me_cookie():
    app, store = app_with_logins()
    browser = app.test_client()
    browser.get("/in?remember=1")
    assert browser.get_cookie("remember_token") is not None
    browser.get("/out")
    assert browser.get_cookie("remember_token") is None and browser.get("/me").text == "nobody"


class RecordingLimiter:
    def __init__(self):
        self.calls = []

    def limit(self, rate, methods=None):
        return lambda blueprint: self.calls.append((rate, methods, blueprint.name))


def test_api_login_gets_the_login_rate_limit():
    limiter = RecordingLimiter()
    app = Flask(__name__)
    ds.limit_api_logins(app, limiter, "30 per minute")  # no such API registered: nothing to do
    assert limiter.calls == []
    app.register_blueprint(Blueprint("SecurityApi", __name__, url_prefix="/api/v1/security"))
    ds.limit_api_logins(app, limiter, "30 per minute")
    assert limiter.calls == [("30 per minute", ["POST"], "SecurityApi")]


def test_api_login_limit_with_flask_limiter():
    flask_limiter = pytest.importorskip("flask_limiter")
    from flask_limiter.util import get_remote_address

    app = Flask(__name__)
    api = Blueprint("SecurityApi", __name__, url_prefix="/api/v1/security")

    @api.post("/login")
    def login():
        return "ok"

    @api.get("/csrf_token/")
    def csrf_token():
        return "ok"

    # The order Superset uses: the API is registered first, the limit is added afterwards.
    app.register_blueprint(api)
    limiter = flask_limiter.Limiter(key_func=get_remote_address)
    limiter.init_app(app)
    ds.limit_api_logins(app, limiter, "3 per minute")

    client = app.test_client()
    assert [client.post("/api/v1/security/login").status_code for _ in range(5)] == [200, 200, 200, 429, 429]
    assert client.get("/api/v1/security/csrf_token/").status_code == 200


# --- the log ------------------------------------------------------------------------------------

class HttpError(Exception):
    """Shaped like werkzeug's HTTPException: a status code and a one-line text."""

    def __init__(self, code):
        super().__init__(f"{code} happened")
        self.code = code


def logged(error) -> logging.LogRecord:
    """What Superset's error handler logs: logger.warning("HTTPException", exc_info=True)."""
    try:
        raise error
    except Exception:  # noqa: BLE001
        return logging.LogRecord("superset.views.error_handling", logging.WARNING, __file__, 1,
                                 "HTTPException", (), sys.exc_info())


def as_written(record: logging.LogRecord) -> str:
    assert ds.ClientErrorsOnOneLine().filter(record) is True  # nothing is dropped, only shortened
    return logging.Formatter("%(levelname)s:%(message)s").format(record)


@pytest.mark.parametrize("code", [401, 404, 429])
def test_a_client_error_is_one_log_line(code):
    assert as_written(logged(HttpError(code))) == f"WARNING:{code} happened"


@pytest.mark.parametrize("error", [HttpError(500), HttpError(502), ValueError("not an HTTP error")])
def test_server_errors_keep_their_traceback(error):
    written = as_written(logged(error))
    assert written.startswith("WARNING:HTTPException\nTraceback (most recent call last)")
    assert type(error).__name__ in written


def test_log_lines_without_an_error_are_untouched():
    record = logging.LogRecord("superset.views.error_handling", logging.INFO, __file__, 1, "hello %s", ("you",), None)
    assert as_written(record) == "INFO:hello you"


def test_werkzeug_errors_in_the_log():
    from werkzeug.exceptions import InternalServerError, TooManyRequests

    assert as_written(logged(TooManyRequests("30 per 1 minute"))) == "WARNING:429 Too Many Requests: 30 per 1 minute"
    assert "Traceback" in as_written(logged(InternalServerError()))


def test_the_log_filter_is_installed_once():
    logger = logging.getLogger("superset.views.error_handling")
    before = list(logger.filters)
    try:
        ds.shorten_client_error_logs()
        ds.shorten_client_error_logs()
        assert sum(isinstance(item, ds.ClientErrorsOnOneLine) for item in logger.filters) == 1
    finally:
        logger.filters[:] = before
