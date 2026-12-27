"""Unit tests for superset/keycloak_auth.py. They need PyJWT[crypto] and Flask, not Superset."""
import json
import sys
import time
import types

import jwt
import keycloak_auth as ka
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from flask import Flask, g, jsonify, session

KEY = "k" * 40
ISSUER = "https://kc.test/realms/superset-demo"


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeJwks:
    def __init__(self, key):
        self.public = key.public_key()

    def get_signing_key_from_jwt(self, token):
        return types.SimpleNamespace(key=self.public)


def make_settings(**overrides):
    env = {"KEYCLOAK_URL": "https://kc.test", "KEYCLOAK_CLIENT_SECRET": "s", "SUPERSET_ADMIN_API_KEY": KEY}
    env.update(overrides)
    return ka.settings_from_env(env)


def make_token(key, kid="k1", **claims):
    now = int(time.time())
    payload = {"iss": ISSUER, "aud": "superset", "azp": "superset", "typ": "Bearer", "iat": now, "exp": now + 300,
               "preferred_username": "sara", "email": "sara@example.com",
               "realm_access": {"roles": ["superset-gamma", "offline_access"]}}
    payload.update({k: v for k, v in claims.items() if v is not None})
    for k, v in claims.items():
        if v is None:
            payload.pop(k, None)
    return jwt.encode(payload, key, algorithm="RS256", headers={"kid": kid})


# --- settings ------------------------------------------------------------------------------

def test_nothing_set_means_disabled():
    s = ka.settings_from_env({})
    assert not s.keycloak_enabled and not s.admin_api_key


def test_config_untouched_without_variables():
    config = {}
    ka.configure(config, {})
    assert config == {}


def test_short_api_key_is_refused():
    with pytest.raises(RuntimeError, match="at least 32"):
        ka.settings_from_env({"SUPERSET_ADMIN_API_KEY": "short"})


def test_keycloak_needs_a_client_secret():
    with pytest.raises(RuntimeError, match="CLIENT_SECRET"):
        ka.settings_from_env({"KEYCLOAK_URL": "https://kc"})


def test_urls_and_trailing_slash():
    s = ka.settings_from_env({"KEYCLOAK_URL": "https://pub:8180/", "KEYCLOAK_INTERNAL_URL": "http://keycloak:8080/",
                              "KEYCLOAK_CLIENT_SECRET": "x"})
    assert s.issuer == "https://pub:8180/realms/superset-demo"
    assert s.jwks_url == "http://keycloak:8080/realms/superset-demo/protocol/openid-connect/certs"
    assert s.metadata_url == "http://keycloak:8080/realms/superset-demo/.well-known/openid-configuration"


def test_role_mapping_parse():
    assert ka.parse_role_mapping("a=Admin, b=Alpha|Gamma") == {"a": ["Admin"], "b": ["Alpha", "Gamma"]}
    with pytest.raises(ValueError):
        ka.parse_role_mapping("broken")


KEYCLOAK_ENV = {"KEYCLOAK_URL": "https://kc", "KEYCLOAK_CLIENT_SECRET": "x"}


def test_configure_sets_oauth(superset_stubs):
    config = {}
    ka.configure(config, KEYCLOAK_ENV)
    assert config["AUTH_TYPE"] == 4  # AUTH_OAUTH
    assert config["OAUTH_PROVIDERS"][0]["name"] == "keycloak"
    assert config["AUTH_ROLES_MAPPING"]["superset-admin"] == ["Admin"]
    assert config["AUTH_ROLES_SYNC_AT_LOGIN"] is True
    assert issubclass(config["CUSTOM_SECURITY_MANAGER"], superset_stubs.base)
    assert callable(config["FLASK_APP_MUTATOR"])


def test_admin_key_alone_keeps_db_login():
    config = {}
    ka.configure(config, {"SUPERSET_ADMIN_API_KEY": KEY})
    assert "AUTH_TYPE" not in config and callable(config["FLASK_APP_MUTATOR"])


# --- claims --------------------------------------------------------------------------------

def test_role_keys_from_all_sources():
    claims = {"realm_access": {"roles": ["a", "b"]}, "resource_access": {"superset": {"roles": ["c"]}, "x": {"roles": ["no"]}},
              "groups": ["/team/one", "b"]}
    assert ka.role_keys_from_claims(claims, "superset") == ["a", "b", "c", "team/one"]


def test_role_keys_ignore_garbage():
    assert ka.role_keys_from_claims({"realm_access": "x", "resource_access": [], "groups": "g"}, "superset") == []


def test_userinfo():
    info = ka.userinfo_from_claims({"preferred_username": "sara", "given_name": "Sara", "email": "s@x"}, "superset")
    assert info == {"username": "sara", "first_name": "Sara", "last_name": "", "email": "s@x", "role_keys": []}


# --- token verification --------------------------------------------------------------------

def verifier(rsa_key):
    return ka.KeycloakTokenVerifier(make_settings(), FakeJwks(rsa_key))


def test_good_token(rsa_key):
    claims = verifier(rsa_key).verify(make_token(rsa_key))
    assert claims["preferred_username"] == "sara"


@pytest.mark.parametrize("changes", [
    {"iss": "http://evil/realms/x"},
    {"aud": "account"},
    {"aud": None},
    {"exp": int(time.time()) - 3600},
    {"exp": None},
    {"typ": "ID"},
    {"typ": "Refresh"},
    {"preferred_username": None, "email": None},
])
def test_bad_claims_rejected(rsa_key, changes):
    with pytest.raises(ka.TokenError):
        verifier(rsa_key).verify(make_token(rsa_key, **changes))


def test_token_signed_by_another_key_rejected(rsa_key, other_key):
    with pytest.raises(ka.TokenError):
        verifier(rsa_key).verify(make_token(other_key))


def test_hs256_token_is_not_keycloak(rsa_key):
    token = jwt.encode({"sub": "1", "exp": int(time.time()) + 60}, "x" * 40, algorithm="HS256")
    assert not ka.looks_like_keycloak_jwt(token)
    assert ka.looks_like_keycloak_jwt(make_token(rsa_key))
    assert not ka.looks_like_keycloak_jwt("notajwt") and not ka.looks_like_keycloak_jwt("a.b.c")


def test_alg_none_rejected(rsa_key):
    token = jwt.encode({"iss": ISSUER, "aud": "superset", "exp": int(time.time()) + 60, "preferred_username": "x"},
                       None, algorithm="none")
    assert not ka.looks_like_keycloak_jwt(token)
    with pytest.raises(ka.TokenError):
        verifier(rsa_key).verify(token)


class BrokenJwks:
    def get_signing_key_from_jwt(self, token):
        raise OSError("connection refused")


def test_jwks_failure_is_a_token_error():
    with pytest.raises(ka.KeycloakUnreachable, match="cannot check"):
        ka.KeycloakTokenVerifier(make_settings(), BrokenJwks()).verify("a.b.c")
    assert issubclass(ka.KeycloakUnreachable, ka.TokenError)


# --- Keycloak's signing keys ------------------------------------------------------------------

def published(*keys):
    """The key set as Keycloak publishes it: (key id, private key) pairs."""
    return {"keys": [{**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": kid, "use": "sig"}
                     for kid, key in keys]}


class FakeKeycloak:
    """Stands in for the HTTP request PyJWT makes for the key set, and for the clock."""

    def __init__(self, monkeypatch, keys=None):
        self.keys, self.fetched, self.now = keys, 0, 1000.0
        keycloak = self

        def fetch_data(client):
            keycloak.fetched += 1
            client.jwk_set_cache.put(keycloak.keys)  # PyJWT keeps what it fetched, or forgets it after a failure
            if keycloak.keys is None:
                raise jwt.PyJWKClientConnectionError('Fail to fetch data from the url, err: "refused"')
            return keycloak.keys

        monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", fetch_data)

    def verifier(self):
        keys = ka.signing_keys("https://kc.test/certs", pause=30, clock=lambda: self.now)
        return ka.KeycloakTokenVerifier(make_settings(), keys)


def test_signing_keys_are_fetched_once(monkeypatch, rsa_key):
    keycloak = FakeKeycloak(monkeypatch, published(("k1", rsa_key)))
    verifier = keycloak.verifier()
    for _ in range(3):
        assert verifier.verify(make_token(rsa_key))["preferred_username"] == "sara"
    assert keycloak.fetched == 1


def test_made_up_key_ids_do_not_make_superset_call_keycloak_each_time(monkeypatch, rsa_key, other_key):
    keycloak = FakeKeycloak(monkeypatch, published(("k1", rsa_key)))
    verifier = keycloak.verifier()
    verifier.verify(make_token(rsa_key))
    for _ in range(5):
        with pytest.raises(ka.TokenError, match="Unable to find a signing key"):
            verifier.verify(make_token(other_key, kid="made-up"))
    assert keycloak.fetched == 1  # the set fetched a moment ago is still the answer

    keycloak.now += 31
    with pytest.raises(ka.TokenError):
        verifier.verify(make_token(other_key, kid="made-up"))
    assert keycloak.fetched == 2


def test_a_new_key_is_found_after_keycloak_rotates(monkeypatch, rsa_key, other_key):
    keycloak = FakeKeycloak(monkeypatch, published(("k1", rsa_key)))
    verifier = keycloak.verifier()
    verifier.verify(make_token(rsa_key))

    keycloak.keys = published(("k1", rsa_key), ("k2", other_key))
    keycloak.now += 31
    assert verifier.verify(make_token(other_key, kid="k2"))["preferred_username"] == "sara"
    assert keycloak.fetched == 2


def test_a_keycloak_that_is_down_is_asked_once_per_pause(monkeypatch, rsa_key):
    keycloak = FakeKeycloak(monkeypatch, keys=None)
    verifier = keycloak.verifier()
    for _ in range(4):
        with pytest.raises(ka.KeycloakUnreachable):
            verifier.verify(make_token(rsa_key))
    assert keycloak.fetched == 1

    keycloak.keys = published(("k1", rsa_key))  # it is back
    keycloak.now += 31
    assert verifier.verify(make_token(rsa_key))["preferred_username"] == "sara"
    assert keycloak.fetched == 2


def test_admin_key_compare():
    assert ka.admin_key_matches(KEY, KEY)
    assert not ka.admin_key_matches(KEY + "x", KEY)
    assert not ka.admin_key_matches("", KEY) and not ka.admin_key_matches(KEY, "")


def test_logout_url():
    url = ka.logout_url(make_settings(), "http://sup/login/")
    assert url == ("https://kc.test/realms/superset-demo/protocol/openid-connect/logout"
                   "?client_id=superset&post_logout_redirect_uri=http%3A%2F%2Fsup%2Flogin%2F")


def test_logout_url_with_id_token_hint():
    url = ka.logout_url(make_settings(), "http://sup/login/", "abc.def.ghi")
    assert "id_token_hint=abc.def.ghi" in url and "client_id=superset" in url


def test_bearer_token_header():
    assert ka.bearer_token("Bearer abc") == "abc"
    assert ka.bearer_token("bearer  abc ") == "abc"
    assert ka.bearer_token("Basic abc") == "" and ka.bearer_token("") == ""


# --- the Flask hook ------------------------------------------------------------------------

class FakeUser:
    def __init__(self, username, roles=(), active=True):
        self.username, self.roles, self.is_active = username, list(roles), active


class FakeSecurityManager:
    auth_roles_sync_at_login = True

    def __init__(self):
        self.users = {"admin": FakeUser("admin", ["Admin"]), "off": FakeUser("off", active=False)}
        self.updated = []

    def find_user(self, username=None):
        return self.users.get(username)

    def _oauth_calculate_user_roles(self, info):
        return [ka.DEFAULT_ROLE_MAPPING[k][0] for k in info["role_keys"] if k in ka.DEFAULT_ROLE_MAPPING] + ["Public"]

    def auth_user_oauth(self, info):
        user = FakeUser(info["username"], self._oauth_calculate_user_roles(info))
        self.users[user.username] = user
        return user

    def update_user(self, user):
        self.updated.append(user.username)


def who_client(monkeypatch, settings, jwks=None):
    """A Flask app with the bearer check and one page that says who the request is."""
    sm = FakeSecurityManager()
    monkeypatch.setitem(sys.modules, "superset.extensions", types.SimpleNamespace(appbuilder=types.SimpleNamespace(sm=sm)))
    app = Flask(__name__)

    @app.get("/who")
    def who():
        user = getattr(g, "user", None)
        return jsonify(user=user.username if user else None, roles=[r for r in user.roles] if user else [],
                       login_user=getattr(g, "_login_user", None) is user)

    ka.install_bearer_auth(app, settings, ka.KeycloakTokenVerifier(settings, jwks) if jwks else None)
    test_client = app.test_client()
    test_client.sm = sm
    return test_client


@pytest.fixture()
def client(monkeypatch, rsa_key):
    return who_client(monkeypatch, make_settings(), FakeJwks(rsa_key))


def ask(client, token=None):
    return client.get("/who", headers={"Authorization": f"Bearer {token}"} if token else {})


def who(client, token=None):
    return ask(client, token).get_json()


def refused(response, status):
    """The answer is a refusal with a message, and the page behind it never ran."""
    return response.status_code == status and set(response.get_json()) == {"message"}


def test_no_header_means_no_user(client):
    assert who(client)["user"] is None


def test_admin_key_logs_in_the_admin(client):
    assert who(client, KEY) == {"user": "admin", "roles": ["Admin"], "login_user": True}


def test_wrong_key_is_refused(client):
    response = ask(client, KEY[:-1] + "z")
    assert refused(response, 401) and response.get_json()["message"] == "Unknown API key or access token."
    assert response.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
    assert refused(ask(client, "a.b"), 401)


def test_admin_key_for_a_missing_or_inactive_user(client):
    del client.sm.users["admin"]
    assert refused(ask(client, KEY), 403)


def test_keycloak_token_registers_and_maps_roles(client, rsa_key):
    body = who(client, make_token(rsa_key))
    assert body["user"] == "sara" and sorted(body["roles"]) == ["Gamma", "Public"]
    assert "sara" in client.sm.users


def test_keycloak_roles_are_synced_on_each_call(client, rsa_key):
    who(client, make_token(rsa_key))
    body = who(client, make_token(rsa_key, realm_access={"roles": ["superset-admin"]}))
    assert sorted(body["roles"]) == ["Admin", "Public"] and client.sm.updated == ["sara"]
    who(client, make_token(rsa_key, realm_access={"roles": ["superset-admin"]}))
    assert client.sm.updated == ["sara"]  # unchanged roles are not written again


def test_inactive_user_is_refused(client, rsa_key):
    assert refused(ask(client, make_token(rsa_key, preferred_username="off")), 403)


def test_bad_keycloak_token_is_refused_with_the_reason(client, rsa_key, other_key):
    forged = ask(client, make_token(other_key))
    assert refused(forged, 401) and "Signature verification failed" in forged.get_json()["message"]
    assert forged.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
    expired = ask(client, make_token(rsa_key, exp=int(time.time()) - 3600))
    assert refused(expired, 401) and "expired" in expired.get_json()["message"]
    assert refused(ask(client, make_token(rsa_key, aud="account")), 401)


def test_keycloak_that_does_not_answer_is_not_the_callers_fault(monkeypatch, rsa_key):
    response = ask(who_client(monkeypatch, make_settings(), BrokenJwks()), make_token(rsa_key))
    assert refused(response, 503) and response.headers["Retry-After"] == "30"
    assert "refused" not in response.get_data(as_text=True)  # what went wrong inside stays in the log


def test_superset_own_token_passes_through_untouched(client):
    token = jwt.encode({"sub": "1", "exp": int(time.time()) + 60}, "x" * 40, algorithm="HS256")
    assert who(client, token)["user"] is None  # left for Flask-JWT-Extended to judge


def test_without_keycloak_only_the_api_key_is_judged_here(monkeypatch, rsa_key):
    client = who_client(monkeypatch, ka.settings_from_env({"SUPERSET_ADMIN_API_KEY": KEY}))
    assert who(client, KEY)["user"] == "admin"
    assert who(client, make_token(rsa_key))["user"] is None  # any three-part token is Superset's to judge
    assert refused(ask(client, KEY + "x"), 401)


def test_admin_key_never_logged(client, caplog):
    with caplog.at_level("INFO"):
        who(client, KEY)
    assert KEY not in caplog.text


# --- CSRF ----------------------------------------------------------------------------------

@pytest.fixture()
def csrf_client(monkeypatch, rsa_key):
    from flask_wtf.csrf import CSRFProtect

    sm = FakeSecurityManager()
    monkeypatch.setitem(sys.modules, "superset.extensions", types.SimpleNamespace(appbuilder=types.SimpleNamespace(sm=sm)))
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "t"
    CSRFProtect(app)  # registered first, like Superset does; our hook must still run before it

    @app.post("/change")
    def change():
        return jsonify(user=g.user.username if getattr(g, "user", None) else None)

    ka.install_bearer_auth(app, make_settings(), ka.KeycloakTokenVerifier(make_settings(), FakeJwks(rsa_key)))
    return app.test_client()


def test_post_with_admin_key_needs_no_csrf_token(csrf_client):
    response = csrf_client.post("/change", headers={"Authorization": f"Bearer {KEY}"})
    assert response.status_code == 200 and response.get_json()["user"] == "admin"


def test_post_with_keycloak_token_needs_no_csrf_token(csrf_client, rsa_key):
    response = csrf_client.post("/change", headers={"Authorization": f"Bearer {make_token(rsa_key)}"})
    assert response.status_code == 200


def test_post_with_a_wrong_key_is_refused(csrf_client):
    assert csrf_client.post("/change", headers={"Authorization": f"Bearer {KEY}x"}).status_code == 401


def test_post_with_a_token_of_supersets_own_still_needs_csrf(csrf_client):
    token = jwt.encode({"sub": "1", "exp": int(time.time()) + 60}, "x" * 40, algorithm="HS256")
    assert csrf_client.post("/change", headers={"Authorization": f"Bearer {token}"}).status_code == 400


def test_post_without_credentials_still_needs_csrf(csrf_client):
    assert csrf_client.post("/change").status_code == 400


# --- production rules ----------------------------------------------------------------------

def test_plain_http_keycloak_is_refused_outside_the_demo():
    with pytest.raises(RuntimeError, match="https://"):
        ka.settings_from_env({"KEYCLOAK_URL": "http://kc", "KEYCLOAK_CLIENT_SECRET": "x"})


@pytest.mark.parametrize("switch", ["SUPERSET_DEMO", "SUPERSET_ALLOW_INSECURE_HTTP"])
def test_plain_http_keycloak_is_allowed_when_asked_for(switch):
    s = ka.settings_from_env({"KEYCLOAK_URL": "http://kc", "KEYCLOAK_CLIENT_SECRET": "x", switch: "1"})
    assert s.issuer == "http://kc/realms/superset-demo"


def test_password_login_is_off_in_production_and_on_in_the_demo():
    assert make_settings().password_login is False
    assert make_settings(SUPERSET_DEMO="1").password_login is True
    assert make_settings(SUPERSET_PASSWORD_LOGIN="1").password_login is True
    assert make_settings(SUPERSET_DEMO="1", SUPERSET_PASSWORD_LOGIN="0").password_login is False


def test_secrets_can_come_from_files(tmp_path):
    (tmp_path / "client").write_text("from-file\n")
    (tmp_path / "key").write_text(KEY + "\n")
    s = ka.settings_from_env({"KEYCLOAK_URL": "https://kc", "KEYCLOAK_CLIENT_SECRET_FILE": str(tmp_path / "client"),
                              "SUPERSET_ADMIN_API_KEY_FILE": str(tmp_path / "key")})
    assert s.client_secret == "from-file" and s.admin_api_key == KEY


def test_unreadable_secret_file_is_an_error(tmp_path):
    with pytest.raises(RuntimeError, match="SUPERSET_ADMIN_API_KEY_FILE"):
        ka.settings_from_env({"SUPERSET_ADMIN_API_KEY_FILE": str(tmp_path / "missing")})


def test_flag_that_is_neither_on_nor_off_is_an_error():
    with pytest.raises(RuntimeError, match="SUPERSET_PASSWORD_LOGIN"):
        make_settings(SUPERSET_PASSWORD_LOGIN="maybe")


# --- Superset's own password login on the API, next to Keycloak ------------------------------

@pytest.fixture()
def login_app():
    app = Flask(__name__)
    app.secret_key = "t"

    @app.post("/api/v1/security/login")
    def api_login():
        return jsonify(access_token="t")

    @app.post("/api/v1/security/refresh")
    def api_refresh():
        return jsonify(access_token="t")

    @app.get("/api/v1/security/csrf_token/")
    def csrf_token():
        return jsonify(result="c")

    return app


def test_password_login_block(login_app):
    ka.install_password_login_block(login_app)
    client = login_app.test_client()
    response = client.post("/api/v1/security/login", json={"username": "admin", "password": "x", "provider": "db"})
    assert response.status_code == 403 and "Keycloak" in response.get_json()["message"]
    assert client.post("/api/v1/security/refresh").status_code == 403
    assert client.get("/api/v1/security/csrf_token/").status_code == 200


@pytest.mark.parametrize("extra, status", [
    ({}, 403),  # production: Keycloak is the only way to prove who you are
    ({"SUPERSET_DEMO": "1"}, 200),
    ({"SUPERSET_PASSWORD_LOGIN": "1"}, 200),
])
def test_keycloak_switches_password_login_off_in_production(superset_stubs, login_app, extra, status):
    config = {}
    ka.configure(config, {**KEYCLOAK_ENV, **extra})
    config["FLASK_APP_MUTATOR"](login_app)
    assert login_app.test_client().post("/api/v1/security/login", json={}).status_code == status


def test_admin_key_without_keycloak_leaves_password_login_alone(login_app):
    config = {}
    ka.configure(config, {"SUPERSET_ADMIN_API_KEY": KEY})
    config["FLASK_APP_MUTATOR"](login_app)
    assert login_app.test_client().post("/api/v1/security/login", json={}).status_code == 200


def test_mutator_keeps_the_one_that_was_there(login_app):
    seen = []
    config = {"FLASK_APP_MUTATOR": seen.append}
    ka.configure(config, {"SUPERSET_ADMIN_API_KEY": KEY})
    config["FLASK_APP_MUTATOR"](login_app)
    assert seen == [login_app]


# --- what the Keycloak login leaves in the session --------------------------------------------

def keycloak_manager():
    config = {}
    ka.configure(config, KEYCLOAK_ENV)
    return config["CUSTOM_SECURITY_MANAGER"]()


def test_access_token_is_not_kept_in_the_session(superset_stubs, login_app):
    manager = keycloak_manager()
    with login_app.test_request_context():
        manager.set_oauth_session("keycloak", {"access_token": "a" * 3000, "id_token": "i"})
        assert dict(session) == {"oauth_provider": "keycloak"}
        manager.set_oauth_session("github", {"access_token": "a"})
        assert manager.base_calls == [("set_oauth_session", "github")]


@pytest.mark.parametrize("length, server_side, kept", [
    (500, False, True),
    (5000, False, False),  # would push a cookie session past what browsers accept
    (5000, True, True),  # server-side sessions have no such limit
])
def test_id_token_is_kept_for_logout_when_it_fits(superset_stubs, login_app, length, server_side, kept):
    manager = keycloak_manager()
    login_app.config["SESSION_SERVER_SIDE"] = server_side
    response = {"id_token": "i" * length,
                "userinfo": {"preferred_username": "sara", "realm_access": {"roles": ["superset-gamma"]}}}
    with login_app.test_request_context():
        info = manager.get_oauth_user_info("keycloak", response)
        assert info["username"] == "sara" and info["role_keys"] == ["superset-gamma"]
        assert (session.get(ka.ID_TOKEN_SESSION_KEY) == "i" * length) is kept
        assert manager.get_oauth_user_info("github", {}) == {"username": "from-base"}


def test_logout_ends_the_keycloak_session_too(superset_stubs, login_app):
    manager = keycloak_manager()
    view = manager.authoauthview()
    view.appbuilder = types.SimpleNamespace(sm=manager)
    with login_app.test_request_context("/logout/", base_url="https://bi.example.com"):
        session[ka.ID_TOKEN_SESSION_KEY] = "abc.def.ghi"
        response = view.logout()
        location = response.headers["Location"]
        assert response.status_code == 302 and superset_stubs.logged_out == [True]
        assert location.startswith("https://kc/realms/superset-demo/protocol/openid-connect/logout?")
        assert "id_token_hint=abc.def.ghi" in location
        assert "post_logout_redirect_uri=https%3A%2F%2Fbi.example.com%2Flogin%2F" in location
        assert ka.ID_TOKEN_SESSION_KEY not in session
