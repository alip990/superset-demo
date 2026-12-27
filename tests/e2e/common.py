"""Shared by the end-to-end checks that GitHub Actions runs against a started stack.

Results go to GitHub as annotations and to the job summary, so a run can be judged from its
summary page. Every check runs even when an earlier one failed: one run shows everything.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterator

import requests
import urllib3

REPO = Path(__file__).resolve().parents[2]
ANNOTATION_LIMIT = 3500  # characters; longer text keeps its start and its end

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # the production test uses a test certificate


# --- GitHub annotations ---------------------------------------------------------------------

def _escape(text: str, *, prop: bool = False) -> str:
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def shorten(text: str, limit: int = ANNOTATION_LIMIT) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n[...]\n{text[-half:]}"


def annotate(level: str, title: str, message: str) -> None:
    """level: notice, warning or error."""
    print(f"::{level} title={_escape(title, prop=True)}::{_escape(shorten(message))}", flush=True)


class Report:
    """Collects the outcome of every check of one job."""

    def __init__(self, name: str):
        self.name = name
        self.passed: list[str] = []
        self.failed: list[str] = []
        self.notes: list[str] = []

    def ok(self, what: str) -> None:
        self.passed.append(what)
        print(f"ok      {what}", flush=True)

    def fail(self, what: str, why: object = "") -> None:
        line = f"{what}: {why}" if str(why) else what
        self.failed.append(line)
        print(f"FAILED  {line}", flush=True)

    def note(self, text: str) -> None:
        """Something worth knowing that does not decide the result."""
        self.notes.append(text)
        print(f"note    {text}", flush=True)

    def expect(self, what: str, condition: object, detail: object = "") -> bool:
        if condition:
            self.ok(what)
        else:
            self.fail(what, detail)
        return bool(condition)

    def equal(self, what: str, got: object, wanted: object) -> bool:
        return self.expect(what, got == wanted, f"got {got!r}, wanted {wanted!r}")

    @contextlib.contextmanager
    def section(self, what: str) -> Iterator[None]:
        """A group of checks. An exception fails this group only; the following groups still run."""
        try:
            yield
        except Exception as exc:  # noqa: BLE001 - whatever went wrong is the finding
            self.fail(what, f"{type(exc).__name__}: {str(exc)[:600]}")

    def finish(self) -> None:
        title = f"{self.name}: {len(self.passed)} checks passed, {len(self.failed)} failed"
        lines = [f"note: {note}" for note in self.notes] + [f"ok: {name}" for name in self.passed]
        annotate("notice", title, "\n".join(lines) or "nothing ran")
        if self.failed:
            annotate("error", f"{self.name}: {len(self.failed)} checks failed", "\n".join(self.failed))
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(f"### {title}\n\n")
                for line in self.failed:
                    handle.write(f"- :x: {line}\n")
                for name in self.passed:
                    handle.write(f"- :white_check_mark: {name}\n")
                for note in self.notes:
                    handle.write(f"- :information_source: {note}\n")
                handle.write("\n")
        sys.exit(1 if self.failed else 0)


# --- small helpers ----------------------------------------------------------------------------

def read_env_file(path: Path | None = None) -> dict[str, str]:
    """KEY=VALUE lines of the .env file the stack was started with ({} when there is none)."""
    path = path or REPO / ".env"
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip()
    return values


def wait_for(what: str, probe: Callable[[], object], timeout: float = 300, pause: float = 3) -> None:
    """Call probe() until it returns something true. Raises with the last reason when time runs out."""
    deadline = time.monotonic() + timeout
    last: object = "no answer"
    while time.monotonic() < deadline:
        try:
            result = probe()
            if result:
                return
            last = result
        except Exception as exc:  # noqa: BLE001 - not up yet
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(pause)
    raise TimeoutError(f"{what} was not ready after {timeout:.0f} s ({str(last)[:300]})")


def run(command: list[str], *, timeout: float = 600, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run a command in the repository, returning its exit code and combined output."""
    return subprocess.run(command, cwd=REPO, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})})


def output_of(done: subprocess.CompletedProcess) -> str:
    return f"{done.stdout}\n{done.stderr}".strip()


# --- Superset API -----------------------------------------------------------------------------

class Api:
    """A small Superset API client. `verify=False` accepts the test certificate."""

    def __init__(self, base: str, *, verify: bool = True):
        self.base = base.rstrip("/")
        self.http = requests.Session()
        self.http.verify = verify
        self.http.headers["Referer"] = self.base + "/"

    def request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", 120)
        kwargs.setdefault("allow_redirects", False)
        return self.http.request(method, f"{self.base}{path}", **kwargs)

    def get(self, path: str, **kwargs: Any) -> requests.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> requests.Response:
        return self.request("POST", path, **kwargs)

    def password_login(self, username: str, password: str) -> int:
        """Superset's own API login. Returns the HTTP status; on 200 the client is signed in."""
        response = self.post("/api/v1/security/login",
                             json={"username": username, "password": password, "provider": "db", "refresh": True})
        if response.status_code == 200:
            self.bearer(response.json()["access_token"])
            csrf = self.get("/api/v1/security/csrf_token/")
            if csrf.status_code == 200:
                self.http.headers["X-CSRFToken"] = csrf.json()["result"]
        return response.status_code

    def bearer(self, token: str) -> "Api":
        """Use a token: the admin API key, a Keycloak access token or one of Superset's own."""
        self.http.headers["Authorization"] = f"Bearer {token}"
        return self

    def me(self) -> tuple[int, str]:
        response = self.get("/api/v1/me/")
        username = response.json().get("result", {}).get("username", "") if response.status_code == 200 else ""
        return response.status_code, username

    def roles(self) -> list[str]:
        response = self.get("/api/v1/me/roles/")
        response.raise_for_status()
        return sorted(response.json()["result"]["roles"])

    def find(self, resource: str, column: str, value: str) -> int | None:
        query = json.dumps({"filters": [{"col": column, "opr": "eq", "value": value}]})
        response = self.get(f"/api/v1/{resource}/", params={"q": query})
        response.raise_for_status()
        result = response.json()["result"]
        return result[0]["id"] if result else None

    def count_rows(self, dataset_id: int, headers: dict[str, str] | None = None) -> int:
        """COUNT(*) of a dataset through the chart data API, as the signed-in user (or a guest token)."""
        body = {
            "datasource": {"id": dataset_id, "type": "table"},
            "force": True,
            "result_format": "json",
            "result_type": "full",
            "queries": [{
                "columns": [], "filters": [], "extras": {}, "orderby": [], "row_limit": 10,
                "metrics": [{"expressionType": "SQL", "sqlExpression": "COUNT(*)", "label": "n"}],
            }],
        }
        response = self.post("/api/v1/chart/data", json=body, headers=headers or {})
        if response.status_code != 200:
            raise AssertionError(f"chart data answered {response.status_code}: {response.text[:400]}")
        return int(response.json()["result"][0]["data"][0]["n"])

    def guest_token(self, dashboard_uuid: str, companies: list[int]) -> str:
        """What a host application asks for on behalf of one of its users."""
        body = {
            "user": {"username": "ci-guest", "first_name": "CI", "last_name": "Guest",
                     "attributes": {"allowed_companies": companies}},
            "resources": [{"type": "dashboard", "id": dashboard_uuid}],
            "rls": [],
        }
        response = self.post("/api/v1/security/guest_token/", json=body)
        if response.status_code != 200:
            raise AssertionError(f"guest token answered {response.status_code}: {response.text[:400]}")
        return response.json()["token"]


def anonymous(base: str, *, verify: bool = True) -> Api:
    return Api(base, verify=verify)
