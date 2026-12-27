"""Reads deployment settings from the environment for superset_config.py.

Kept free of Superset imports so it can be unit-tested on its own (tests/test_deploy_settings.py).

Two rules shape everything here:

* Production is the default. A value is only relaxed when `SUPERSET_DEMO=1` says this is
  the local demo, so a forgotten variable fails closed instead of open.
* Problems are collected and reported together, so one start-up shows every missing or
  unsafe setting at once.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Iterable, Mapping
from urllib.parse import quote, urlsplit

TRUE = {"1", "true", "yes", "on"}
FALSE = {"0", "false", "no", "off"}

MIN_SECRET_LENGTH = 32
MIN_PASSWORD_LENGTH = 12

# Values that ship in this repository or in Superset itself. Never acceptable outside the demo.
KNOWN_PUBLIC_VALUES = {
    "change-me-demo-secret-key-please-rotate",
    "demo-guest-token-secret",
    "test-guest-secret-change-me",
    "host-app-demo",
    "postgres",
    "superset",
    "admin",
    "bi_reader",
    "changeme",
    "change-me",
}

ONE_YEAR = 365 * 24 * 3600

# "30 per minute", "50/second", "1000 per 5 minutes"; several limits are joined with ";".
RATE_LIMIT = re.compile(r"\d+\s*(?:per|/)\s*(?:\d+\s*)?(?:second|minute|hour|day|month|year)s?", re.IGNORECASE)


class SettingsError(RuntimeError):
    """The environment is not complete or not safe enough to start with."""


class Env:
    """Typed access to environment variables.

    `NAME_FILE` (the path of a Docker or Kubernetes secret file) wins over `NAME`.
    An empty value counts as not set, because Compose passes `${NAME:-}` as an empty string.
    """

    def __init__(self, environ: Mapping[str, str] | None = None, *, demo: bool | None = None):
        self._environ = os.environ if environ is None else environ
        self.problems: list[str] = []
        self.demo = self.flag("SUPERSET_DEMO") if demo is None else demo

    # --- plain values ---------------------------------------------------------------------

    def text(self, name: str, default: str = "") -> str:
        path = self._environ.get(f"{name}_FILE", "").strip()
        if path:
            try:
                with open(path, encoding="utf-8") as handle:
                    value = handle.read().strip()
            except OSError as exc:
                self.problems.append(f"{name}_FILE: cannot read {path} ({exc.strerror or exc})")
                return default
            return value or default
        return self._environ.get(name, "").strip() or default

    def flag(self, name: str, default: bool = False) -> bool:
        raw = self.text(name).lower()
        if not raw:
            return default
        if raw in TRUE:
            return True
        if raw in FALSE:
            return False
        self.problems.append(f"{name}: expected 1 or 0 (also true/false, yes/no, on/off), got {raw!r}")
        return default

    def integer(self, name: str, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
        raw = self.text(name)
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            self.problems.append(f"{name}: expected a whole number, got {raw!r}")
            return default
        if minimum is not None and value < minimum:
            self.problems.append(f"{name}: must be at least {minimum}, got {value}")
            return default
        if maximum is not None and value > maximum:
            self.problems.append(f"{name}: must be at most {maximum}, got {value}")
            return default
        return value

    def choice(self, name: str, default: str, allowed: Iterable[str]) -> str:
        raw = self.text(name)
        if not raw:
            return default
        by_lower = {item.lower(): item for item in allowed}
        if raw.lower() in by_lower:
            return by_lower[raw.lower()]
        self.problems.append(f"{name}: expected one of {', '.join(sorted(by_lower.values()))}, got {raw!r}")
        return default

    def items(self, name: str) -> list[str]:
        """A list written with commas and/or spaces."""
        return [part for part in re.split(r"[,\s]+", self.text(name)) if part]

    def origins(self, name: str) -> list[str]:
        """`scheme://host[:port]` values, de-duplicated, in the order given."""
        found: list[str] = []
        for item in self.items(name):
            origin = as_origin(item)
            if origin is None:
                self.problems.append(f"{name}: {item!r} is not an address like https://app.example.com")
            elif origin not in found:
                found.append(origin)
        return found

    def rate_limit(self, name: str, default: str) -> str:
        """A Flask-Limiter limit such as '30 per minute'."""
        raw = self.text(name, default)
        parts = [part.strip() for part in raw.split(";") if part.strip()]
        if parts and all(RATE_LIMIT.fullmatch(part) for part in parts):
            return ";".join(parts)
        self.problems.append(f"{name}: expected a limit like '30 per minute', got {raw!r}")
        return default

    # --- secrets --------------------------------------------------------------------------

    def secret(self, name: str, demo_value: str | None = None, *, min_length: int = MIN_SECRET_LENGTH) -> str:
        """A value that must be private.

        In production it has to be set, long enough, and not one of the values published in
        this repository. In the demo the published value is the fallback.
        """
        value = self.text(name)
        if not value:
            if self.demo and demo_value is not None:
                return demo_value
            self.problems.append(f"{name} is not set")
            return ""
        if not self.demo:
            if value in KNOWN_PUBLIC_VALUES:
                self.problems.append(f"{name} is a published demo value; generate a private one")
            elif len(value) < min_length:
                self.problems.append(f"{name} is too short ({len(value)} characters, need {min_length} or more)")
        return value

    # --- outcome --------------------------------------------------------------------------

    def check(self, subject: str = "Superset will not start with these settings") -> None:
        """Raise one error that lists every problem found so far."""
        if not self.problems:
            return
        lines = "\n".join(f"  - {problem}" for problem in dict.fromkeys(self.problems))
        raise SettingsError(
            f"{subject}:\n"
            f"{lines}\n"
            "Set them in the environment (or the .env file). docs/PRODUCTION.md lists every setting. "
            "For the local demo only, SUPERSET_DEMO=1 allows the built-in demo values."
        )


def as_origin(value: str) -> str | None:
    """'https://app.example.com/' -> 'https://app.example.com'; None when it is not an origin."""
    parts = urlsplit(value.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username or parts.password:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def template_origin(url_template: str) -> str | None:
    """Origin of a map tile template: 'https://{s}.tiles.example.com/{z}/{x}/{y}.png' -> 'https://*.tiles.example.com'."""
    match = re.match(r"^(https?)://([^/?#]+)", url_template.strip())
    if not match:
        return None
    host = re.sub(r"\{[^}]*\}", "*", match.group(2))
    return f"{match.group(1)}://{host}"


def public_url(env: Env) -> str:
    """The address people open in their browser, without a trailing slash.

    It decides whether cookies are HTTPS-only, so production needs it and needs it to be https.
    `SUPERSET_ALLOW_INSECURE_HTTP=1` accepts plain http for a closed network without TLS.
    """
    raw = env.text("SUPERSET_PUBLIC_URL", "http://localhost:8088" if env.demo else "")
    if not raw:
        env.problems.append("SUPERSET_PUBLIC_URL is not set (the address people open, e.g. https://bi.example.com)")
        return ""
    origin = as_origin(raw)
    if origin is None:
        env.problems.append(f"SUPERSET_PUBLIC_URL: {raw!r} is not an address like https://bi.example.com (no path)")
        return ""
    if origin.startswith("http://") and not env.demo and not env.flag("SUPERSET_ALLOW_INSECURE_HTTP"):
        env.problems.append(
            "SUPERSET_PUBLIC_URL must start with https:// "
            "(SUPERSET_ALLOW_INSECURE_HTTP=1 accepts http on a closed network without TLS)"
        )
    return origin


# --- databases ----------------------------------------------------------------------------

def database_uri(env: Env) -> str:
    """SQLAlchemy URI of Superset's own metadata database.

    `SUPERSET_DATABASE_URI` is used as is. Otherwise the URI is built from DATABASE_HOST,
    DATABASE_PORT, DATABASE_NAME, DATABASE_USER and DATABASE_PASSWORD, with the user and the
    password escaped, so any character is allowed in them.
    """
    uri = env.text("SUPERSET_DATABASE_URI")
    if uri:
        return uri
    user = env.text("DATABASE_USER", "postgres" if env.demo else "superset")
    password = env.secret("DATABASE_PASSWORD", "postgres", min_length=MIN_PASSWORD_LENGTH)
    host = env.text("DATABASE_HOST", "db")
    port = env.integer("DATABASE_PORT", 5432, minimum=1, maximum=65535)
    name = env.text("DATABASE_NAME", "superset")
    uri = f"postgresql+psycopg2://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}/{quote(name, safe='')}"
    sslmode = env.choice("DATABASE_SSLMODE", "", ["disable", "allow", "prefer", "require", "verify-ca", "verify-full"])
    return f"{uri}?sslmode={sslmode}" if sslmode else uri


def engine_options(uri: str, pool_size: int) -> dict[str, Any]:
    """Connection pool of the metadata database, sized for one gunicorn worker.

    Every worker thread can hold one connection, so `pool_size` follows the thread count.
    In total the workers open at most workers x (pool_size + 5) connections.
    """
    if uri.startswith("sqlite"):
        return {}
    options: dict[str, Any] = {
        "pool_pre_ping": True,  # replaces a connection the database or a firewall closed
        "pool_recycle": 1800,
        "pool_size": pool_size,
        "max_overflow": 5,
        "pool_timeout": 30,
    }
    if uri.startswith("postgresql"):
        options["connect_args"] = {"connect_timeout": 10, "application_name": "superset"}
    return options


def redis_base_url(env: Env) -> str:
    """REDIS_URL without a database number; callers add /0, /1, ... themselves."""
    url = env.text("REDIS_URL", "redis://redis:6379")
    parts = urlsplit(url)
    if parts.scheme not in ("redis", "rediss") or not parts.hostname:
        env.problems.append("REDIS_URL: expected redis://[:password@]host:port")
        return "redis://redis:6379"
    if parts.path not in ("", "/") and not re.fullmatch(r"/\d+", parts.path):
        env.problems.append("REDIS_URL: give the address without a path or database number")
    return f"{parts.scheme}://{parts.netloc}"


def redis_cache(base_url: str, database: int, prefix: str, timeout: int, **extra: Any) -> dict[str, Any]:
    """A Flask-Caching Redis backend."""
    return {
        "CACHE_TYPE": "RedisCache",
        "CACHE_DEFAULT_TIMEOUT": timeout,
        "CACHE_KEY_PREFIX": prefix,
        "CACHE_REDIS_URL": f"{base_url}/{database}",
        **extra,
    }


def tolerant_session_encoder(app: Any) -> None:
    """Let server-side sessions store Flask-Babel lazy strings.

    Flask-AppBuilder flashes a lazy string after one of its forms is saved. flask-session's
    msgpack encoder rejects that type, and the request would end in an error page. Storing
    such values as plain text is exactly what the cookie session does.
    """
    serializer = getattr(app.session_interface, "serializer", None)
    if app.config.get("SESSION_SERVER_SIDE") and hasattr(serializer, "encoder"):
        import msgspec

        serializer.encoder = msgspec.msgpack.Encoder(enc_hook=str)


def end_sessions_at_logout(app: Any) -> None:
    """Server-side sessions: logging out deletes the session, and nothing brings it back.

    Flask-Login only takes the user out of the session, and flask-session writes the whole
    session again at the end of every request. A request that started before the logout and
    ends after it (a slow chart query, say) would write the signed-in session back: the user
    who just logged out is signed in again, and so is anybody holding the old cookie.

    So the session is deleted from Redis the moment the user logs out, and a request no longer
    creates the session it read: if that session changed it is replaced only while it is still
    there, and if it did not change only its expiry is renewed. The second half also keeps a
    request that changed nothing from undoing what another request wrote in the meantime.
    """
    interface = app.session_interface
    client = getattr(interface, "client", None)
    if not app.config.get("SESSION_SERVER_SIDE") or client is None:
        return
    from flask import session
    from flask_login import user_logged_out

    open_session = interface.open_session

    def open_and_note(app: Any, request: Any) -> Any:
        opened = open_session(app, request)
        # flask-session answers an id it does not know with an empty session under a new id.
        opened.read_from = interface.key_prefix + opened.sid if opened else None
        return opened

    def write(lifetime: Any, saved: Any, store_id: str) -> None:
        seconds = int(lifetime.total_seconds())
        if getattr(saved, "read_from", None) != store_id:
            client.set(name=store_id, value=interface.serializer.encode(saved), ex=seconds)  # a new session
        elif saved.modified:
            client.set(name=store_id, value=interface.serializer.encode(saved), ex=seconds, xx=True)  # if it exists
        else:
            client.expire(store_id, seconds)

    def end_session(sender: Any, **extra: Any) -> None:
        sid = getattr(session, "sid", None)
        if sid:
            client.delete(interface.key_prefix + sid)
        clear_cookie = session.get("_remember")  # Flask-Login's note to itself: drop the "remember me" cookie
        session.clear()
        if clear_cookie:
            session["_remember"] = clear_cookie

    interface.open_session = open_and_note
    interface._upsert_session = write
    user_logged_out.connect(end_session, app, weak=False)


def limit_api_logins(app: Any, limiter: Any, rate: str) -> None:
    """Put the login rate limit on the API's password login as well.

    Flask-AppBuilder applies AUTH_RATE_LIMIT to the login form only. /api/v1/security/login
    checks the same passwords, so without this they could be guessed at the general API rate.
    """
    blueprint = app.blueprints.get("SecurityApi")  # Flask-AppBuilder's /api/v1/security/login and /refresh
    if blueprint is not None:
        limiter.limit(rate, methods=["POST"])(blueprint)


# --- the log ----------------------------------------------------------------------------------

class ClientErrorsOnOneLine(logging.Filter):
    """Keep the log line of an HTTP error below 500 and drop its traceback.

    Superset logs every HTTP error with a traceback: a 404 for a mistyped address, a 429 for a
    refused login attempt. For those the traceback says nothing, and while somebody scans the
    site or guesses passwords it is most of the log. Errors from 500 up keep theirs.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        error = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
        code = getattr(error, "code", None)
        if isinstance(code, int) and code < 500:
            record.msg, record.args = "%s", (error,)  # e.g. "429 Too Many Requests: 30 per 1 minute"
            record.exc_info = record.exc_text = None
        return True


_client_errors_on_one_line = ClientErrorsOnOneLine()


def shorten_client_error_logs() -> None:
    """Install the filter above on the logger Superset reports HTTP errors with."""
    logging.getLogger("superset.views.error_handling").addFilter(_client_errors_on_one_line)


# --- browser security headers ---------------------------------------------------------------

def parse_csp_extra(text: str, problems: list[str] | None = None) -> dict[str, list[str]]:
    """'img-src https://a.example; connect-src https://b.example wss://c.example' -> dict."""
    extra: dict[str, list[str]] = {}
    for part in filter(None, (piece.strip() for piece in text.split(";"))):
        directive, *sources = part.split()
        if not re.fullmatch(r"[a-z][a-z-]*-src|frame-ancestors|form-action|base-uri", directive) or not sources:
            if problems is not None:
                problems.append(f"SUPERSET_CSP_EXTRA: cannot read {part!r}, expected 'directive source [source ...]'")
            continue
        extra.setdefault(directive, []).extend(sources)
    return extra


def content_security_policy(
    *,
    frame_ancestors: Iterable[str] = (),
    tile_origins: Iterable[str] = (),
    extra: Mapping[str, Iterable[str]] | None = None,
) -> dict[str, list[str]]:
    """The Content-Security-Policy for Superset 6.1.

    Starts from what Superset's own pages need (the same shape as its built-in policy, minus
    the third-party hosts this deployment does not use) and adds only what is asked for:

    * `frame_ancestors`: sites allowed to show Superset in an iframe.
    * `tile_origins`: map tile servers (`img-src` and `connect-src`).
    * `extra`: anything else, per directive.

    Fonts and styles are same-origin only: the image serves the Vazirmatn font itself.
    """
    policy: dict[str, list[str]] = {
        "base-uri": ["'self'"],
        "default-src": ["'self'"],
        "img-src": ["'self'", "blob:", "data:"],
        "worker-src": ["'self'", "blob:"],
        "connect-src": ["'self'"],
        "object-src": ["'none'"],
        "style-src": ["'self'", "'unsafe-inline'"],
        "font-src": ["'self'", "data:"],
        # A per-response nonce is added by Talisman; 'strict-dynamic' lets those scripts load
        # the rest of the app, including the Jalali plugin bundle.
        "script-src": ["'self'", "'strict-dynamic'"],
        "frame-ancestors": ["'self'"],
    }

    def add(directive: str, sources: Iterable[str]) -> None:
        target = policy.setdefault(directive, [])
        for source in sources:
            if source and source not in target:
                target.append(source)

    add("frame-ancestors", frame_ancestors)
    add("img-src", tile_origins)
    add("connect-src", tile_origins)
    for directive, sources in (extra or {}).items():
        add(directive, sources)
    return policy


def talisman_config(
    policy: Mapping[str, list[str]],
    *,
    secure_cookies: bool,
    samesite: str,
    allow_framing: bool,
    hsts_seconds: int = ONE_YEAR,
    report_uri: str = "",
    report_only: bool = False,
) -> dict[str, Any]:
    """Keyword arguments for flask_talisman.Talisman.init_app, as Superset passes them."""
    return {
        "content_security_policy": {name: list(sources) for name, sources in policy.items()},
        "content_security_policy_nonce_in": ["script-src"],
        "content_security_policy_report_uri": report_uri or None,
        # Talisman refuses report-only without somewhere to send the reports.
        "content_security_policy_report_only": bool(report_only and report_uri),
        # TLS ends at the reverse proxy, which also does the http -> https redirect.
        "force_https": False,
        "session_cookie_secure": secure_cookies,
        "session_cookie_samesite": samesite,
        # With embedding, frame-ancestors decides who may frame the page and the older
        # X-Frame-Options header (which cannot list sites) is left out.
        "frame_options": None if allow_framing else "SAMEORIGIN",
        "strict_transport_security": hsts_seconds > 0,
        "strict_transport_security_max_age": hsts_seconds,
        "strict_transport_security_include_subdomains": False,
        "referrer_policy": "strict-origin-when-cross-origin",
    }
