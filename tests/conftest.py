"""Shared by the unit tests. None of them needs Superset itself: the modules under superset/
are written so that their logic runs with Flask alone, and Superset is stubbed where it is touched.
"""
import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "superset"))

# Every environment variable the settings read starts with one of these.
SETTING_PREFIXES = ("SUPERSET_", "GUEST_TOKEN_", "DATABASE_", "SERVER_", "REDIS_", "MAP_TILE_", "TALISMAN_",
                    "KEYCLOAK_", "GUNICORN_", "WORKER_", "ACCESS_LOG_", "ERROR_LOG_", "BI_DATABASE_")


class StubSecurityManager:
    """Stands in for Superset's security manager (and for Flask-AppBuilder's OAuth view)."""

    def __init__(self):
        self.base_calls = []

    def set_oauth_session(self, provider, oauth_response):
        self.base_calls.append(("set_oauth_session", provider))

    def get_oauth_user_info(self, provider, resp):
        self.base_calls.append(("get_oauth_user_info", provider))
        return {"username": "from-base"}


@pytest.fixture()
def superset_stubs(monkeypatch):
    """Just enough of Superset and Flask-AppBuilder for keycloak_auth.build_security_manager()."""
    logged_out = []
    monkeypatch.setitem(sys.modules, "superset.security",
                        types.SimpleNamespace(SupersetSecurityManager=StubSecurityManager))
    monkeypatch.setitem(sys.modules, "flask_appbuilder", types.SimpleNamespace(expose=lambda *a, **k: (lambda f: f)))
    monkeypatch.setitem(sys.modules, "flask_appbuilder.const", types.SimpleNamespace(AUTH_OAUTH=4))
    monkeypatch.setitem(sys.modules, "flask_appbuilder.security", types.ModuleType("flask_appbuilder.security"))
    monkeypatch.setitem(sys.modules, "flask_appbuilder.security.views",
                        types.SimpleNamespace(AuthOAuthView=StubSecurityManager))
    monkeypatch.setitem(sys.modules, "flask_login",
                        types.SimpleNamespace(logout_user=lambda: logged_out.append(True)))
    return types.SimpleNamespace(logged_out=logged_out, base=StubSecurityManager)


@pytest.fixture()
def load_settings_file(monkeypatch):
    """Run one of the settings files under superset/ with exactly the given environment.

    Returns its UPPERCASE names (what Superset copies from superset_config.py) plus, as
    "module", the module itself.
    """

    def load(filename: str, env: dict) -> dict:
        for name in list(os.environ):
            if name.startswith(SETTING_PREFIXES):
                monkeypatch.delenv(name)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        spec = importlib.util.spec_from_file_location(Path(filename).stem, REPO / "superset" / filename)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        found = {name: getattr(module, name) for name in dir(module) if name.isupper()}
        found["module"] = module
        return found

    return load
