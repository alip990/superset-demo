"""The init job (superset/init_superset.py) and the gunicorn settings (superset/gunicorn_conf.py)."""
import deploy_settings as ds
import init_superset
import pytest

PASSWORD = "a-long-enough-password"
KEY = "k" * 40
KEYCLOAK = {"KEYCLOAK_URL": "https://sso.example.com"}


# --- which admin accounts the init job creates -----------------------------------------------

def users(**env):
    return [(user["username"], user["needs_password"]) for user in init_superset.wanted_users(ds.Env(env))]


def test_demo_gets_the_admin_login():
    assert users(SUPERSET_DEMO="1") == [("admin", True)]


def test_production_with_a_password():
    assert users(SUPERSET_ADMIN_PASSWORD=PASSWORD) == [("admin", True)]
    assert users(SUPERSET_ADMIN_PASSWORD=PASSWORD, SUPERSET_ADMIN_USERNAME="root") == [("root", True)]


def test_production_with_nothing_still_asks_for_an_admin():
    # ensure_user() then stops with "SUPERSET_ADMIN_PASSWORD is not set": somebody must be able to log in.
    assert users() == [("admin", True)]


def test_api_key_alone_makes_an_admin_nobody_can_log_in_as():
    assert users(SUPERSET_ADMIN_API_KEY=KEY) == [("admin", False)]


def test_keycloak_alone_needs_no_local_admin():
    assert users(**KEYCLOAK) == []
    assert users(SUPERSET_ADMIN_PASSWORD=PASSWORD, **KEYCLOAK) == [("admin", True)]


def test_api_key_with_its_own_user():
    env = {"SUPERSET_ADMIN_API_KEY": KEY, "SUPERSET_ADMIN_API_KEY_USER": "svc-api"}
    assert users(**env) == [("svc-api", False)]
    assert users(SUPERSET_ADMIN_PASSWORD=PASSWORD, **env) == [("admin", True), ("svc-api", False)]
    assert users(**env, **KEYCLOAK) == [("svc-api", False)]


def test_key_user_name_without_a_key_is_ignored():
    assert users(SUPERSET_ADMIN_API_KEY_USER="svc-api", SUPERSET_ADMIN_PASSWORD=PASSWORD) == [("admin", True)]


def test_emails():
    env = ds.Env({"SUPERSET_ADMIN_PASSWORD": PASSWORD, "SUPERSET_ADMIN_EMAIL": "ops@example.com",
                  "SUPERSET_ADMIN_API_KEY": KEY, "SUPERSET_ADMIN_API_KEY_USER": "svc-api"})
    assert [user["email"] for user in init_superset.wanted_users(env)] == ["ops@example.com", "svc-api@service.local"]


# --- creating them -----------------------------------------------------------------------------

class FakeSecurityManager:
    def __init__(self, existing=(), refuse=False):
        self.existing, self.refuse, self.added = set(existing), refuse, []

    def find_user(self, username=None):
        return username in self.existing

    def find_role(self, name):
        return f"role:{name}"

    def add_user(self, username, first_name, last_name, email, role, password=""):
        if self.refuse:
            return False
        self.added.append({"username": username, "email": email, "role": role, "password": password})
        return True


ADMIN = {"username": "admin", "email": "admin@example.com", "needs_password": True}
SERVICE = {"username": "svc-api", "email": "svc-api@service.local", "needs_password": False}


def test_existing_user_is_never_changed():
    sm = FakeSecurityManager(existing=["admin"])
    init_superset.ensure_user(sm, ds.Env({"SUPERSET_ADMIN_PASSWORD": "another-long-password"}), ADMIN)
    assert sm.added == []


def test_admin_is_created_with_the_given_password():
    sm = FakeSecurityManager()
    init_superset.ensure_user(sm, ds.Env({"SUPERSET_ADMIN_PASSWORD": PASSWORD}), ADMIN)
    assert sm.added == [{"username": "admin", "email": "admin@example.com", "role": "role:Admin", "password": PASSWORD}]


def test_demo_admin_password():
    sm = FakeSecurityManager()
    init_superset.ensure_user(sm, ds.Env({"SUPERSET_DEMO": "1"}), ADMIN)
    assert sm.added[0]["password"] == "admin"


@pytest.mark.parametrize("env, reason", [
    ({}, "SUPERSET_ADMIN_PASSWORD is not set"),
    ({"SUPERSET_ADMIN_PASSWORD": "short"}, "SUPERSET_ADMIN_PASSWORD is too short (5 characters, need 12 or more)"),
    ({"SUPERSET_ADMIN_PASSWORD": "admin"}, "SUPERSET_ADMIN_PASSWORD is a published demo value"),
])
def test_weak_admin_password_stops_the_init_job(env, reason):
    sm = FakeSecurityManager()
    with pytest.raises(ds.SettingsError, match="SUPERSET_ADMIN_PASSWORD") as error:
        init_superset.ensure_user(sm, ds.Env(env), ADMIN)
    assert reason in str(error.value) and sm.added == []


def test_service_user_gets_a_password_nobody_knows():
    sm = FakeSecurityManager()
    init_superset.ensure_user(sm, ds.Env({}), SERVICE)
    init_superset.ensure_user(sm, ds.Env({}), {**SERVICE, "username": "svc-other"})
    first, second = (user["password"] for user in sm.added)
    assert len(first) >= 48 and first != second


def test_user_that_cannot_be_created_stops_the_init_job():
    with pytest.raises(SystemExit, match="could not create user 'admin'"):
        init_superset.ensure_user(FakeSecurityManager(refuse=True), ds.Env({"SUPERSET_ADMIN_PASSWORD": PASSWORD}), ADMIN)


# --- gunicorn ---------------------------------------------------------------------------------

def test_gunicorn_defaults(load_settings_file):
    conf = load_settings_file("gunicorn_conf.py", {})["module"]
    assert conf.wsgi_app == "superset.app:create_app()"
    assert conf.bind == "0.0.0.0:8088"
    assert (conf.workers, conf.threads, conf.worker_class) == (2, 8, "gthread")
    assert (conf.timeout, conf.graceful_timeout, conf.keepalive) == (120, 30, 5)
    assert (conf.max_requests, conf.max_requests_jitter) == (2000, 200)
    assert conf.worker_tmp_dir == "/dev/shm"
    assert conf.accesslog == "-" and conf.errorlog == "-"


def test_gunicorn_follows_the_environment(load_settings_file):
    conf = load_settings_file("gunicorn_conf.py", {
        "SERVER_WORKER_AMOUNT": "4", "SERVER_THREADS_AMOUNT": "16", "GUNICORN_TIMEOUT": "300",
        "SUPERSET_BIND_ADDRESS": "127.0.0.1", "SUPERSET_PORT": "9000", "WORKER_MAX_REQUESTS": "0",
    })["module"]
    assert conf.bind == "127.0.0.1:9000"
    assert (conf.workers, conf.threads, conf.timeout, conf.max_requests) == (4, 16, 300, 0)


def test_gunicorn_refuses_a_bad_number(load_settings_file, capsys):
    with pytest.raises(SystemExit) as stop:
        load_settings_file("gunicorn_conf.py", {"SERVER_WORKER_AMOUNT": "lots", "SERVER_THREADS_AMOUNT": "0"})
    message = capsys.readouterr().err
    assert stop.value.code == 1
    assert "SERVER_WORKER_AMOUNT: expected a whole number" in message
    assert "SERVER_THREADS_AMOUNT: must be at least 1" in message
