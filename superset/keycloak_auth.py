"""Keycloak login and API tokens for Superset 6.1.0.

Everything is switched on by environment variables, so the demo behaves exactly as
before when none of them are set:

  KEYCLOAK_URL              browser-facing base URL, e.g. http://localhost:8180
  KEYCLOAK_INTERNAL_URL     base URL Superset itself uses to reach Keycloak (default: KEYCLOAK_URL)
  KEYCLOAK_REALM            default "superset-demo"
  KEYCLOAK_CLIENT_ID        default "superset"
  KEYCLOAK_CLIENT_SECRET    required with KEYCLOAK_URL
  KEYCLOAK_ROLE_MAPPING     see DEFAULT_ROLE_MAPPING below
  SUPERSET_ADMIN_API_KEY    long random secret (32+ characters); lets scripts call the API as an admin
  SUPERSET_PASSWORD_LOGIN   1/0: keep Superset's own password login on the API next to Keycloak
                            (default: on in the demo, off in production)

Every variable can also be given as NAME_FILE, the path of a secret file.

Three things happen in `configure()`:

1. Web login goes through Keycloak (OpenID Connect, authorization code flow). The
   user's Keycloak realm roles and groups are mapped to Superset roles on every login.
2. The REST API accepts `Authorization: Bearer <Keycloak access token>`. The token is
   verified against the realm's public keys (signature, issuer, audience, expiry).
   The Keycloak user is created in Superset on first use and gets the mapped roles.
   Service accounts (client_credentials grant) work the same way.
3. The REST API accepts `Authorization: Bearer <SUPERSET_ADMIN_API_KEY>` and acts as
   the Superset user named by SUPERSET_ADMIN_API_KEY_USER (default "admin").

Superset's own tokens from /api/v1/security/login are signed with HS256, so neither of the
checks above touches them. In production that password login is switched off while Keycloak
is on (see SUPERSET_PASSWORD_LOGIN): otherwise a local account would be a way around
Keycloak's own protections, such as a second factor or its lock-out after wrong passwords.

A bearer value that fails is answered here, before Superset sees it: 401 for a Keycloak token
that is not accepted and for a value that is no token at all (a mistyped API key), 403 when the
account is switched off in Superset, 503 while Keycloak's keys cannot be fetched.
"""
from __future__ import annotations

import hmac
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from deploy_settings import Env

log = logging.getLogger("keycloak_auth")

MIN_API_KEY_LENGTH = 32
ID_TOKEN_SESSION_KEY = "keycloak_id_token"
# A browser drops a cookie above about 4 KB, so a cookie session only keeps a small ID token.
MAX_ID_TOKEN_IN_COOKIE = 2000
# Asymmetric algorithms only. A token that claims HS256 or "none" is never a Keycloak token.
KEYCLOAK_ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "ES256"]
# Keycloak's signing keys: how long a fetched set is trusted, and the shortest time between two fetches.
SIGNING_KEYS_LIFETIME = 300
SIGNING_KEYS_PAUSE = 30

# Keycloak role (or group) -> Superset roles. Override with KEYCLOAK_ROLE_MAPPING="a=Admin,b=Alpha|Gamma".
DEFAULT_ROLE_MAPPING = {
    "superset-admin": ["Admin"],
    "superset-alpha": ["Alpha"],
    "superset-gamma": ["Gamma"],
    "superset-sql-lab": ["sql_lab"],
    "superset-traffic": ["TrafficCompanyUser"],
}


@dataclass(frozen=True)
class Settings:
    keycloak_url: str = ""
    keycloak_internal_url: str = ""
    realm: str = "superset-demo"
    client_id: str = "superset"
    client_secret: str = ""
    admin_api_key: str = ""
    admin_api_key_user: str = "admin"
    registration_role: str = "Public"
    role_mapping: Mapping[str, list[str]] = field(default_factory=lambda: dict(DEFAULT_ROLE_MAPPING))
    # Superset's own /api/v1/security/login while Keycloak is on.
    password_login: bool = True

    @property
    def keycloak_enabled(self) -> bool:
        return bool(self.keycloak_url)

    @property
    def issuer(self) -> str:
        return f"{self.keycloak_url}/realms/{self.realm}"

    @property
    def internal_realm_url(self) -> str:
        return f"{self.keycloak_internal_url or self.keycloak_url}/realms/{self.realm}"

    @property
    def jwks_url(self) -> str:
        return f"{self.internal_realm_url}/protocol/openid-connect/certs"

    @property
    def metadata_url(self) -> str:
        return f"{self.internal_realm_url}/.well-known/openid-configuration"


def parse_role_mapping(text: str) -> dict[str, list[str]]:
    """'superset-admin=Admin,reports=Alpha|sql_lab' -> {'superset-admin': ['Admin'], ...}."""
    mapping: dict[str, list[str]] = {}
    for item in filter(None, (part.strip() for part in text.split(","))):
        key, sep, roles = item.partition("=")
        names = [name.strip() for name in roles.split("|") if name.strip()]
        if not sep or not key.strip() or not names:
            raise ValueError(f"KEYCLOAK_ROLE_MAPPING: cannot read {item!r}, expected key=Role[|Role]")
        mapping[key.strip()] = names
    return mapping


def settings_from_env(env: Mapping[str, str] | None = None) -> Settings:
    reader = Env(env)
    insecure_ok = reader.demo or reader.flag("SUPERSET_ALLOW_INSECURE_HTTP")
    url = reader.text("KEYCLOAK_URL").rstrip("/")
    secret = reader.text("KEYCLOAK_CLIENT_SECRET")
    if url and not secret:
        raise RuntimeError("KEYCLOAK_URL is set but KEYCLOAK_CLIENT_SECRET is empty")
    if url.startswith("http://") and not insecure_ok:
        raise RuntimeError(
            "KEYCLOAK_URL must start with https:// "
            "(SUPERSET_ALLOW_INSECURE_HTTP=1 accepts http on a closed network without TLS)"
        )
    key = reader.text("SUPERSET_ADMIN_API_KEY")
    if key and len(key) < MIN_API_KEY_LENGTH:
        raise RuntimeError(
            f"SUPERSET_ADMIN_API_KEY must be at least {MIN_API_KEY_LENGTH} characters "
            "(try: python -c 'import secrets; print(secrets.token_urlsafe(48))')"
        )
    mapping = dict(DEFAULT_ROLE_MAPPING)
    if reader.text("KEYCLOAK_ROLE_MAPPING"):
        mapping = parse_role_mapping(reader.text("KEYCLOAK_ROLE_MAPPING"))
    settings = Settings(
        keycloak_url=url,
        keycloak_internal_url=reader.text("KEYCLOAK_INTERNAL_URL").rstrip("/"),
        realm=reader.text("KEYCLOAK_REALM", "superset-demo"),
        client_id=reader.text("KEYCLOAK_CLIENT_ID", "superset"),
        client_secret=secret,
        admin_api_key=key,
        admin_api_key_user=reader.text("SUPERSET_ADMIN_API_KEY_USER", "admin"),
        registration_role=reader.text("KEYCLOAK_DEFAULT_ROLE", "Public"),
        role_mapping=mapping,
        password_login=reader.flag("SUPERSET_PASSWORD_LOGIN", reader.demo),
    )
    if reader.problems:  # an unreadable NAME_FILE or a flag that is neither 1 nor 0
        raise RuntimeError("; ".join(reader.problems))
    return settings


# --- claims -> Superset user ---------------------------------------------------------------

def role_keys_from_claims(claims: Mapping[str, Any], client_id: str) -> list[str]:
    """Realm roles, this client's roles and groups (without the leading slash), de-duplicated."""
    keys: list[str] = []

    def add(values: Any) -> None:
        if isinstance(values, (list, tuple)):
            for value in values:
                if isinstance(value, str) and value not in keys:
                    keys.append(value)

    realm_access = claims.get("realm_access")
    if isinstance(realm_access, Mapping):
        add(realm_access.get("roles"))
    resource_access = claims.get("resource_access")
    if isinstance(resource_access, Mapping):
        client = resource_access.get(client_id)
        if isinstance(client, Mapping):
            add(client.get("roles"))
    groups = claims.get("groups")
    if isinstance(groups, (list, tuple)):
        add([g.lstrip("/") for g in groups if isinstance(g, str)])
    return keys


def userinfo_from_claims(claims: Mapping[str, Any], client_id: str) -> dict[str, Any]:
    """The dict Flask-AppBuilder's auth_user_oauth() expects."""
    username = claims.get("preferred_username") or claims.get("email") or ""
    return {
        "username": username,
        "first_name": claims.get("given_name", "") or "",
        "last_name": claims.get("family_name", "") or "",
        "email": claims.get("email", "") or "",
        "role_keys": role_keys_from_claims(claims, client_id),
    }


class TokenError(Exception):
    """The bearer token is not an acceptable Keycloak access token."""


class KeycloakUnreachable(TokenError):
    """Nobody can tell whether the token is good: Keycloak's signing keys cannot be fetched."""


def signing_keys(url: str, pause: float = SIGNING_KEYS_PAUSE, clock: Callable[[], float] = time.monotonic) -> Any:
    """Keycloak's public keys: fetched from `url`, trusted for five minutes, then fetched again.

    PyJWT also fetches them whenever a token names a key that is not in the set it has; that is
    how a newly rotated key is found. Left like that, anybody could make Superset call Keycloak
    once per request by sending tokens with made-up key ids, and each of those requests would
    wait for a Keycloak that is down. So two fetches are at least `pause` seconds apart, and a
    failed fetch is remembered for as long.

    A key that Keycloak no longer lists stops being accepted when the set is fetched again.
    """
    import jwt

    lock = threading.Lock()
    last: dict[str, Any] = {}

    class SigningKeys(jwt.PyJWKClient):
        def fetch_data(self) -> Any:
            with lock:
                if not last or clock() - last["at"] >= pause:
                    try:
                        last["keys"], last["failure"] = super().fetch_data(), None
                    except Exception as exc:  # noqa: BLE001 - whatever it was, there are no keys
                        last["keys"], last["failure"] = None, str(exc) or type(exc).__name__
                    last["at"] = clock()
                if last["failure"] is not None:
                    raise jwt.PyJWKClientConnectionError(last["failure"])
                return last["keys"]

    return SigningKeys(url, lifespan=SIGNING_KEYS_LIFETIME, timeout=5)


class KeycloakTokenVerifier:
    """Checks a Keycloak access token: signature (JWKS), issuer, audience, expiry and type."""

    def __init__(self, settings: Settings, jwks_client: Any = None):
        self.settings = settings
        self._jwks = jwks_client if jwks_client is not None else signing_keys(settings.jwks_url)

    def verify(self, token: str) -> dict[str, Any]:
        import jwt

        try:
            key = self._jwks.get_signing_key_from_jwt(token).key
        except jwt.PyJWKClientConnectionError as exc:
            raise KeycloakUnreachable(f"cannot check the token: {exc}") from exc
        except jwt.PyJWTError as exc:  # not a token, or signed with a key Keycloak does not list
            raise TokenError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - whatever else keeps the keys away
            raise KeycloakUnreachable(f"cannot check the token: {exc}") from exc
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=KEYCLOAK_ALGORITHMS,
                issuer=self.settings.issuer,
                audience=self.settings.client_id,
                options={"require": ["exp", "iss", "aud"]},
                leeway=10,
            )
        except jwt.PyJWTError as exc:
            raise TokenError(str(exc)) from exc
        if claims.get("typ", "Bearer") != "Bearer":
            raise TokenError(f"token type {claims.get('typ')!r} is not an access token")
        if not (claims.get("preferred_username") or claims.get("email")):
            raise TokenError("token has no preferred_username or email")
        return claims


def logout_url(settings: Settings, return_to: str, id_token: str | None = None) -> str:
    """Keycloak's end-session URL. The ID token hint lets it log out without asking again."""
    from urllib.parse import urlencode

    params = {"client_id": settings.client_id, "post_logout_redirect_uri": return_to}
    if id_token:
        params["id_token_hint"] = id_token
    query = urlencode(params)
    return f"{settings.issuer}/protocol/openid-connect/logout?{query}"


def looks_like_keycloak_jwt(token: str) -> bool:
    """True for a three-part JWT whose header names an asymmetric algorithm."""
    if token.count(".") != 2:
        return False
    try:
        import jwt

        return jwt.get_unverified_header(token).get("alg") in KEYCLOAK_ALGORITHMS
    except Exception:
        return False


def admin_key_matches(token: str, key: str) -> bool:
    if not key or not token:
        return False
    return hmac.compare_digest(token.encode(), key.encode())


# --- Flask wiring --------------------------------------------------------------------------

def bearer_token(header: str) -> str:
    scheme, _, value = (header or "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def install_bearer_auth(app: Any, settings: Settings, verifier: KeycloakTokenVerifier | None = None) -> None:
    """Accept the admin API key and Keycloak access tokens on any request, and refuse what is neither."""
    from flask import g, jsonify, request

    if settings.keycloak_enabled and verifier is None:
        verifier = KeycloakTokenVerifier(settings)

    def sm():
        from superset.extensions import appbuilder

        return appbuilder.sm

    def as_user(user: Any) -> None:
        # Same pair of attributes Flask-Login and Flask-AppBuilder read; no session cookie is issued.
        g._login_user = user
        g.user = user
        g.bearer_authenticated = True

    def resolve_keycloak_user(claims: Mapping[str, Any]) -> Any:
        info = userinfo_from_claims(claims, settings.client_id)
        manager = sm()
        user = manager.find_user(username=info["username"])
        if user is None:
            return manager.auth_user_oauth(info)  # registers the user with the mapped roles
        if not user.is_active:
            return None
        if manager.auth_roles_sync_at_login:
            wanted = set(manager._oauth_calculate_user_roles(info))
            if wanted != set(user.roles):
                user.roles = list(wanted)
                manager.update_user(user)
        return user

    def refuse(status: int, message: str):  # noqa: ANN202
        response = jsonify(message=message)
        response.status_code = status
        if status == 401:
            response.headers["WWW-Authenticate"] = 'Bearer error="invalid_token"'
        elif status == 503:
            response.headers["Retry-After"] = str(SIGNING_KEYS_PAUSE)
        return response

    def authenticate_bearer():  # noqa: ANN202
        token = bearer_token(request.headers.get("Authorization", ""))
        if not token:
            return None
        if admin_key_matches(token, settings.admin_api_key):
            user = sm().find_user(username=settings.admin_api_key_user)
            if user is None or not user.is_active:
                app.logger.error("admin API key used but user %r is missing or inactive", settings.admin_api_key_user)
                return refuse(403, "The API key is right, but its Superset user is missing or switched off.")
            as_user(user)
            app.logger.info("admin API key: %s %s as %s", request.method, request.path, user.username)
            return None
        if verifier is not None and looks_like_keycloak_jwt(token):
            # Superset signs its own tokens with a shared secret (HS256), so this one can only be
            # Keycloak's. Handing a refused one on would get Superset's "422, not one of mine".
            try:
                claims = verifier.verify(token)
            except KeycloakUnreachable as exc:
                app.logger.error("Keycloak token for %s %s cannot be checked: %s", request.method, request.path, exc)
                return refuse(503, "The access token cannot be checked right now: Keycloak does not answer.")
            except TokenError as exc:
                app.logger.warning("Keycloak token rejected for %s %s: %s", request.method, request.path, exc)
                return refuse(401, f"The access token was not accepted: {exc}")
            user = resolve_keycloak_user(claims)
            if user is None:
                return refuse(403, "This account is not allowed into Superset.")
            as_user(user)
            return None
        if token.count(".") != 2:
            # Superset's own tokens have three parts, so this is no token: a mistyped or retired API key.
            app.logger.warning("bearer value refused for %s %s: not the API key and not a token",
                               request.method, request.path)
            return refuse(401, "Unknown API key or access token.")
        return None  # one of Superset's own tokens: Superset judges it

    # First in line, so it runs before the CSRF check and before Flask-AppBuilder reads current_user.
    app.before_request_funcs.setdefault(None, []).insert(0, authenticate_bearer)

    # A request that proves who it is with an Authorization header cannot be forged by another
    # website (browsers never add that header by themselves), so the CSRF token is not needed.
    csrf = app.extensions.get("csrf")
    if csrf is not None:
        original_protect = csrf.protect

        def protect(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            if getattr(g, "bearer_authenticated", False):
                g.csrf_valid = True
                return None
            return original_protect(*args, **kwargs)

        csrf.protect = protect


def install_password_login_block(app: Any) -> None:
    """Refuse Superset's own password login on the API (and its token refresh)."""
    from flask import jsonify, request

    blocked = {"/api/v1/security/login", "/api/v1/security/refresh"}

    def no_password_login():  # noqa: ANN202
        if request.method == "POST" and request.path.rstrip("/") in blocked:
            return jsonify(message="Password login is switched off here. Sign in through Keycloak, "
                                   "or send a Keycloak token or the admin API key."), 403
        return None

    app.before_request_funcs.setdefault(None, []).insert(0, no_password_login)


def build_security_manager():
    """The Superset security manager that reads roles from Keycloak at login."""
    from flask import current_app, redirect, request, session
    from flask_appbuilder import expose
    from flask_appbuilder.security.views import AuthOAuthView
    from flask_login import logout_user
    from superset.security import SupersetSecurityManager

    class KeycloakAuthView(AuthOAuthView):
        @expose("/logout/")
        def logout(self):  # noqa: ANN201
            # Ending only the Superset session would let the next "Sign in" log straight back in
            # through the still-open Keycloak session, so end that one too.
            id_token = session.pop(ID_TOKEN_SESSION_KEY, None)
            logout_user()
            settings = self.appbuilder.sm.keycloak_settings
            return redirect(logout_url(settings, request.host_url + "login/", id_token))

    class KeycloakSecurityManager(SupersetSecurityManager):
        keycloak_settings: Settings = Settings()
        authoauthview = KeycloakAuthView

        def set_oauth_session(self, provider: str, oauth_response: Mapping[str, Any]) -> None:
            # Flask-AppBuilder would keep the access token in the session. Nothing reads it
            # afterwards, and in a cookie session it can push the cookie past what a browser accepts.
            if provider != "keycloak":
                super().set_oauth_session(provider, oauth_response)
                return
            session["oauth_provider"] = provider

        def get_oauth_user_info(self, provider: str, resp: Mapping[str, Any]):  # noqa: ANN201
            if provider != "keycloak":
                return super().get_oauth_user_info(provider, resp)
            settings = self.keycloak_settings
            # Kept for logout only (see KeycloakAuthView). Without it Keycloak asks "do you want to log out?".
            id_token = resp.get("id_token") or ""
            if id_token and (current_app.config.get("SESSION_SERVER_SIDE") or len(id_token) <= MAX_ID_TOKEN_IN_COOKIE):
                session[ID_TOKEN_SESSION_KEY] = id_token
            claims: dict[str, Any] = dict(resp.get("userinfo") or {})
            access_token = resp.get("access_token")
            if access_token:
                try:
                    claims.update(KeycloakTokenVerifier(settings).verify(access_token))
                except TokenError as exc:
                    log.warning("Keycloak access token not usable for roles, using the ID token only: %s", exc)
            info = userinfo_from_claims(claims, settings.client_id)
            log.info("Keycloak login: %s with role keys %s", info["username"], info["role_keys"])
            return info

    return KeycloakSecurityManager


def configure(config: dict[str, Any], env: Mapping[str, str] | None = None) -> Settings:
    """Apply to superset_config.py globals. Does nothing when no variable is set."""
    settings = settings_from_env(env)
    if not (settings.keycloak_enabled or settings.admin_api_key):
        return settings

    if settings.keycloak_enabled:
        from flask_appbuilder.const import AUTH_OAUTH

        security_manager = build_security_manager()
        security_manager.keycloak_settings = settings
        config["CUSTOM_SECURITY_MANAGER"] = security_manager
        config["AUTH_TYPE"] = AUTH_OAUTH
        config["AUTH_USER_REGISTRATION"] = True
        config["AUTH_USER_REGISTRATION_ROLE"] = settings.registration_role
        config["AUTH_ROLES_SYNC_AT_LOGIN"] = True
        config["AUTH_ROLES_MAPPING"] = dict(settings.role_mapping)
        config["OAUTH_PROVIDERS"] = [
            {
                "name": "keycloak",
                "icon": "fa-key",
                "token_key": "access_token",
                "remote_app": {
                    "client_id": settings.client_id,
                    "client_secret": settings.client_secret,
                    "server_metadata_url": settings.metadata_url,
                    "client_kwargs": {"scope": "openid email profile"},
                },
            }
        ]

    previous = config.get("FLASK_APP_MUTATOR")

    def mutator(app):  # noqa: ANN001, ANN202
        if previous is not None:
            previous(app)
        install_bearer_auth(app, settings)
        if settings.keycloak_enabled and not settings.password_login:
            install_password_login_block(app)

    config["FLASK_APP_MUTATOR"] = mutator
    return settings
