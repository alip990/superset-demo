"""Unit tests for superset/keycloak_auth.py. They need PyJWT[crypto] and Flask, not Superset."""
import sys
import time
import types
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from flask import Flask, g, jsonify

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "superset"))
import keycloak_auth as ka  # noqa: E402

KEY = "k" * 40
ISSUER = "http://kc.test/realms/superset-demo"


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
    env = {"KEYCLOAK_URL": "http://kc.test", "KEYCLOAK_CLIENT_SECRET": "s", "SUPERSET_ADMIN_API_KEY": KEY}
    env.update(overrides)
    return ka.settings_from_env(env)


def make_token(key, **claims):
    now = int(time.time())
    payload = {"iss": ISSUER, "aud": "superset", "azp": "superset", "typ": "Bearer", "iat": now, "exp": now + 300,
               "preferred_username": "sara", "email": "sara@example.com",
               "realm_access": {"roles": ["superset-gamma", "offline_access"]}}
    payload.update({k: v for k, v in claims.items() if v is not None})
    for k, v in claims.items():
        if v is None:
            payload.pop(k, None)
    return jwt.encode(payload, key, algorithm="RS256", headers={"kid": "k1"})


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
        ka.settings_from_env({"KEYCLOAK_URL": "http://kc"})


def test_urls_and_trailing_slash():
    s = ka.settings_from_env({"KEYCLOAK_URL": "http://pub:8180/", "KEYCLOAK_INTERNAL_URL": "http://keycloak:8080/",
                              "KEYCLOAK_CLIENT_SECRET": "x"})
    assert s.issuer == "http://pub:8180/realms/superset-demo"
    assert s.jwks_url == "http://keycloak:8080/realms/superset-demo/protocol/openid-connect/certs"
    assert s.metadata_url == "http://keycloak:8080/realms/superset-demo/.well-known/openid-configuration"


def test_role_mapping_parse():
    assert ka.parse_role_mapping("a=Admin, b=Alpha|Gamma") == {"a": ["Admin"], "b": ["Alpha", "Gamma"]}
    with pytest.raises(ValueError):
        ka.parse_role_mapping("broken")


def test_configure_sets_oauth(monkeypatch):
    class Base:
        pass

    monkeypatch.setitem(sys.modules, "superset.security", types.SimpleNamespace(SupersetSecurityManager=Base))
    monkeypatch.setitem(sys.modules, "flask_appbuilder", types.SimpleNamespace(expose=lambda *a, **k: (lambda f: f)))
    monkeypatch.setitem(sys.modules, "flask_appbuilder.const", types.SimpleNamespace(AUTH_OAUTH=4))
    monkeypatch.setitem(sys.modules, "flask_appbuilder.security", types.ModuleType("flask_appbuilder.security"))
    monkeypatch.setitem(sys.modules, "flask_appbuilder.security.views", types.SimpleNamespace(AuthOAuthView=Base))
    monkeypatch.setitem(sys.modules, "flask_login", types.SimpleNamespace(logout_user=lambda: None))
    config = {}
    ka.configure(config, {"KEYCLOAK_URL": "http://kc", "KEYCLOAK_CLIENT_SECRET": "x"})
    assert config["AUTH_TYPE"] == 4  # AUTH_OAUTH
    assert config["OAUTH_PROVIDERS"][0]["name"] == "keycloak"
    assert config["AUTH_ROLES_MAPPING"]["superset-admin"] == ["Admin"]
    assert config["AUTH_ROLES_SYNC_AT_LOGIN"] is True
    assert issubclass(config["CUSTOM_SECURITY_MANAGER"], Base)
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


def test_jwks_failure_is_a_token_error():
    class Broken:
        def get_signing_key_from_jwt(self, token):
            raise OSError("connection refused")

    with pytest.raises(ka.TokenError, match="cannot check"):
        ka.KeycloakTokenVerifier(make_settings(), Broken()).verify("a.b.c")


def test_admin_key_compare():
    assert ka.admin_key_matches(KEY, KEY)
    assert not ka.admin_key_matches(KEY + "x", KEY)
    assert not ka.admin_key_matches("", KEY) and not ka.admin_key_matches(KEY, "")


def test_logout_url():
    url = ka.logout_url(make_settings(), "http://sup/login/")
    assert url == ("http://kc.test/realms/superset-demo/protocol/openid-connect/logout"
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


@pytest.fixture()
def client(monkeypatch, rsa_key):
    sm = FakeSecurityManager()
    monkeypatch.setitem(sys.modules, "superset.extensions", types.SimpleNamespace(appbuilder=types.SimpleNamespace(sm=sm)))
    app = Flask(__name__)

    @app.get("/who")
    def who():
        user = getattr(g, "user", None)
        return jsonify(user=user.username if user else None, roles=[r for r in user.roles] if user else [],
                       login_user=getattr(g, "_login_user", None) is user)

    ka.install_bearer_auth(app, make_settings(), ka.KeycloakTokenVerifier(make_settings(), FakeJwks(rsa_key)))
    test_client = app.test_client()
    test_client.sm = sm
    return test_client


def who(client, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.get("/who", headers=headers).get_json()


def test_no_header_means_no_user(client):
    assert who(client)["user"] is None


def test_admin_key_logs_in_the_admin(client):
    assert who(client, KEY) == {"user": "admin", "roles": ["Admin"], "login_user": True}


def test_wrong_key_is_nobody(client):
    assert who(client, KEY[:-1] + "z")["user"] is None


def test_admin_key_for_a_missing_or_inactive_user(client):
    del client.sm.users["admin"]
    assert who(client, KEY)["user"] is None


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
    assert who(client, make_token(rsa_key, preferred_username="off"))["user"] is None


def test_bad_keycloak_token_is_nobody(client, rsa_key, other_key):
    assert who(client, make_token(other_key))["user"] is None
    assert who(client, make_token(rsa_key, aud="account"))["user"] is None


def test_superset_own_token_passes_through_untouched(client):
    token = jwt.encode({"sub": "1", "exp": int(time.time()) + 60}, "x" * 40, algorithm="HS256")
    assert who(client, token)["user"] is None  # left for Flask-JWT-Extended to judge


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


def test_post_with_bad_bearer_still_needs_csrf(csrf_client):
    assert csrf_client.post("/change", headers={"Authorization": f"Bearer {KEY}x"}).status_code == 400


def test_post_without_credentials_still_needs_csrf(csrf_client):
    assert csrf_client.post("/change").status_code == 400
