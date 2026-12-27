"""End-to-end checks of a started stack, run by GitHub Actions:

    python tests/e2e/check.py demo         docker-compose.yml as it comes
    python tests/e2e/check.py keycloak     docker-compose.yml with the keycloak profile
    python tests/e2e/check.py production   docker-compose.prod.yml behind the nginx example, over https

The data is backups/synthetic-bi.sql, so the expected row counts are known.
"""
from __future__ import annotations

import re
import sys
import threading
import time
from dataclasses import dataclass, field

import requests

import browser as web
from common import Api, Report, anonymous, output_of, read_env_file, run, shorten, wait_for

TOTAL_ROWS = 300_004  # backups/synthetic-bi.sql
TEHRAN, QOM = 2, 3  # company ids in that file; company 1 is their parent
FONT_BYTES = 111_152
TILE_SERVER = "https://tile.openstreetmap.org"


@dataclass
class Stack:
    name: str
    base: str  # Superset as a browser reaches it
    https: bool = False
    verify: bool = True
    admin: tuple[str, str] | None = ("admin", "admin")  # a local admin login, if there is one
    api_key: str = ""
    api_key_user: str = "admin"
    demo_logins: bool = True  # bootstrap created the username = password logins
    password_login: bool = True  # Superset's own /api/v1/security/login is open
    swagger: bool = True
    host_app: str = ""  # the demo host application, when it runs
    embed_origins: list[str] = field(default_factory=list)  # sites allowed to embed; empty = any (demo)
    keycloak: str = ""
    client_secret: str = ""
    image: str = "superset-demo:6.1.0-pg"

    def api(self) -> Api:
        return anonymous(self.base, verify=self.verify)

    def admin_api(self) -> Api:
        """An API client with admin rights: the API key when there is one, else the admin login."""
        api = self.api()
        if self.api_key:
            return api.bearer(self.api_key)
        status = api.password_login(*self.admin)
        if status != 200:
            raise AssertionError(f"admin login answered {status}")
        return api


def stack_for(mode: str) -> Stack:
    env = read_env_file()
    if mode == "demo":
        return Stack("demo", "http://localhost:8088", host_app="http://localhost:8090")
    if mode == "keycloak":
        return Stack("keycloak", "http://localhost:8088", host_app="http://localhost:8090",
                     api_key=env["SUPERSET_ADMIN_API_KEY"], password_login=False,
                     keycloak=env["KEYCLOAK_URL"], client_secret=env["KEYCLOAK_CLIENT_SECRET"])
    if mode == "production":
        return Stack("production", env["SUPERSET_PUBLIC_URL"], https=True, verify=False,
                     admin=(env["SUPERSET_ADMIN_USERNAME"], env["SUPERSET_ADMIN_PASSWORD"]),
                     api_key=env["SUPERSET_ADMIN_API_KEY"], api_key_user=env["SUPERSET_ADMIN_API_KEY_USER"],
                     demo_logins=False, swagger=False, embed_origins=env["SUPERSET_EMBED_ORIGINS"].split(),
                     image="superset-traffic:6.1.0")
    raise SystemExit("usage: check.py demo|keycloak|production")


# --- what every stack has to get right ---------------------------------------------------------

def check_headers(report: Report, stack: Stack) -> None:
    response = stack.api().get("/login/")
    headers = response.headers
    report.equal("login page answers", response.status_code, 200)

    policy = {}
    for part in filter(None, (piece.split() for piece in headers.get("Content-Security-Policy", "").split(";"))):
        policy[part[0]] = part[1:]
    report.expect("Content-Security-Policy is sent", "default-src" in policy, sorted(policy))
    report.expect("scripts need the per-response nonce",
                  any(source.startswith("'nonce-") for source in policy.get("script-src", [])),
                  policy.get("script-src"))
    report.equal("plugins and objects are refused (object-src)", policy.get("object-src"), ["'none'"])
    wanted_ancestors = ["'self'", *(stack.embed_origins or ["*"])]
    report.equal("frame-ancestors lists who may embed", policy.get("frame-ancestors"), wanted_ancestors)
    other_sites = sorted({source for name, sources in policy.items() if name != "frame-ancestors"
                          for source in sources if "//" in source} - {TILE_SERVER})
    report.expect("the policy allows no site except the map tile server", not other_sites, other_sites)

    report.equal("X-Content-Type-Options", headers.get("X-Content-Type-Options"), "nosniff")
    report.equal("Referrer-Policy", headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
    report.equal("no X-Frame-Options next to frame-ancestors", headers.get("X-Frame-Options"), None)
    if stack.https:
        report.equal("Strict-Transport-Security", headers.get("Strict-Transport-Security"), "max-age=31536000")
    else:
        report.equal("no Strict-Transport-Security over http", headers.get("Strict-Transport-Security"), None)
    report.equal("no CORS header for other sites", headers.get("Access-Control-Allow-Origin"), None)

    cookies = [cookie for cookie in response.raw.headers.getlist("Set-Cookie") if cookie.startswith("session=")]
    if cookies:
        flags = cookies[0].lower()
        report.expect("session cookie flags (HttpOnly, SameSite=Lax, Secure over https)",
                      "httponly" in flags and "samesite=lax" in flags and ("secure" in flags) == stack.https,
                      cookies[0].split(";", 1)[-1])
    else:
        report.note("the login page set no session cookie; its flags are checked in the browser")


def check_plugin_and_font(report: Report, admin: Api) -> None:
    health = admin.get("/superset-jalali/health")
    body = health.json() if health.status_code == 200 else {}
    report.expect("Jalali plugin reports healthy", body.get("ok") is True, f"{health.status_code} {health.text[:200]}")
    if body.get("bundle"):
        bundle = admin.get(f"/superset-jalali/static/{body['bundle']}")
        report.expect("Jalali bundle is served as JavaScript",
                      bundle.status_code == 200 and "javascript" in bundle.headers.get("Content-Type", ""),
                      f"{bundle.status_code} {bundle.headers.get('Content-Type')}")
        report.note(f"superset-jalali {body.get('version')}, bundle {body['bundle']} ({len(bundle.content)} bytes)")
    font = admin.get("/static/assets/vazirmatn/Vazirmatn-Variable.woff2")
    report.expect("Vazirmatn font is served by Superset", font.status_code == 200 and len(font.content) == FONT_BYTES,
                  f"{font.status_code}, {len(font.content)} bytes")


def check_logins(report: Report, stack: Stack) -> None:
    if stack.api_key:
        report.equal("admin API key acts as its user", stack.api().bearer(stack.api_key).me(),
                     (200, stack.api_key_user))
        wrong_key = stack.api_key[:-1] + ("0" if stack.api_key[-1] != "0" else "1")
        report.equal("a wrong API key is refused", stack.api().bearer(wrong_key).me(), (401, ""))
    report.equal("no credentials is nobody", stack.api().me()[0], 401)

    if not stack.password_login:
        api = stack.api()
        report.equal("Superset's own password login is switched off next to Keycloak",
                     api.password_login("admin", "admin"), 403)
        return
    if stack.admin:
        api = stack.api()
        report.equal("admin can sign in on the API", api.password_login(*stack.admin), 200)
        report.equal("and is the admin", api.me(), (200, stack.admin[0]))
        report.equal("a wrong password is refused", stack.api().password_login(stack.admin[0], "not-the-password"), 401)
    if not stack.demo_logins:
        report.equal("the demo login admin / admin does not exist", stack.api().password_login("admin", "admin"), 401)
        report.equal("the demo logins from bootstrap do not exist", stack.api().password_login("fkreza", "fkreza"), 401)

    swagger = stack.admin_api().get("/swagger/v1").status_code
    if stack.swagger:
        report.expect("API explorer is there in the demo", swagger != 404, swagger)
    else:
        report.equal("API explorer is off in production", swagger, 404)


def check_data(report: Report, stack: Stack, admin: Api) -> dict:
    """Row counts through Superset: the BI connection, the Jalali SQL and who sees which company."""
    found: dict = {}
    for slug in ("traffic-fa", "traffic-fa-embedded"):
        report.expect(f"dashboard {slug} exists", admin.find("dashboard", "slug", slug))
    violation = admin.find("dataset", "table_name", "violation")
    scoped = admin.find("dataset", "table_name", "violation_scoped")
    report.expect("datasets exist", violation and scoped, (violation, scoped))

    report.equal("an admin sees every row", admin.count_rows(violation), TOTAL_ROWS)
    columns = [column["column_name"] for column in admin.get(f"/api/v1/dataset/{violation}").json()["result"]["columns"]]
    jalali = [name for name in columns if "jalali" in name.lower()]
    report.expect("the dataset has Jalali calculated columns", jalali, columns)
    report.note(f"Jalali columns on the dataset: {', '.join(jalali[:12])}")

    embedded = admin.get("/api/v1/dashboard/traffic-fa-embedded/embedded").json()["result"]
    found["uuid"] = embedded["uuid"]
    report.equal("the embedded dashboard accepts the configured sites (none listed = any, demo only)",
                 embedded["allowed_domains"], stack.embed_origins)

    # A guest token carries the companies its holder may see; the embedded dataset filters on them.
    def as_guest(companies: list[int]) -> int:
        token = admin.guest_token(embedded["uuid"], companies)
        return stack.api().count_rows(scoped, headers={"X-GuestToken": token})

    tehran, qom = as_guest([TEHRAN]), as_guest([QOM])
    found.update(tehran=tehran, qom=qom)
    report.expect("a guest sees only the companies in the token",
                  tehran > 0 and qom > 0 and tehran + qom == TOTAL_ROWS, f"Tehran {tehran}, Qom {qom}")
    report.equal("a guest with both companies sees every row", as_guest([TEHRAN, QOM]), TOTAL_ROWS)
    report.equal("a guest with no company sees nothing", as_guest([]), 0)
    refused = stack.api().post("/api/v1/chart/data", json={"datasource": {"id": scoped, "type": "table"},
                                                             "queries": [{"columns": [], "metrics": ["count"]}]})
    report.expect("without a token the data is refused", refused.status_code in (401, 403), refused.status_code)

    if stack.demo_logins and stack.password_login:
        counts = {}
        for username in ("fkreza", "fkreza90", "navidahmadian"):
            api = stack.api()
            report.equal(f"demo login {username}", api.password_login(username, username), 200)
            counts[username] = api.count_rows(violation)
        report.equal("row filter: a user of the parent company sees everything", counts["fkreza"], TOTAL_ROWS)
        report.equal("row filter: a Tehran user sees Tehran only", counts["fkreza90"], tehran)
        report.equal("row filter: a Qom user sees Qom only", counts["navidahmadian"], qom)
    return found


def check_rate_limit(report: Report, stack: Stack) -> None:
    """Run last: afterwards this address is locked out of logins for a minute."""
    api = stack.api()
    path = "/api/v1/security/login" if stack.password_login else "/api/v1/security/refresh"
    statuses = [api.post(path, json={"username": "nobody", "password": "wrong", "provider": "db"}).status_code
                for _ in range(75)]
    first_429 = statuses.index(429) if 429 in statuses else None
    report.note(f"75 wrong logins in a row: first answers {statuses[:3]}, {statuses.count(401)} were tried (401), "
                f"first 429 at attempt {None if first_429 is None else first_429 + 1}")
    if stack.password_login:
        # 30 a minute, counted per minute from the first attempt. A burst that starts at the end of
        # one minute can use what is left of it plus the next one, so 60 is the most that get through.
        report.expect("password guessing on the API is slowed down (30 a minute, then 429)",
                      first_429 is not None and statuses.count(401) <= 60, statuses)

    if first_429 is not None:
        # Superset logs every HTTP error with a traceback; refused attempts must not flood the log.
        log = compose("logs", "--no-color", "--tail", "600", "superset", timeout=120).stdout
        refused = [line for line in log.splitlines() if "Too Many Requests" in line or "RateLimitExceeded" in line]
        report.expect("a refused attempt is one log line, not a traceback",
                      refused and not any("RateLimitExceeded" in line for line in refused),
                      shorten("\n".join(refused[-8:]), 900) or "nothing about it in the log")


# --- the browser -------------------------------------------------------------------------------

ACCESS_LINE = re.compile(r':(?P<time>\d\d:\d\d:\d\d) [^\]]*\] "(?P<method>[A-Z]+) (?P<path>[^ ?"]+)[^"]*" (?P<status>\d+) '
                         r'\S+ "[^"]*" "(?P<agent>[^"]*)" (?P<took>[\d.]+)')


def superset_log_since(started: float) -> str:
    """What Superset logged since then, for the detail of a failed check: its requests (without
    static files and query strings) and every line that is not a request."""
    seconds = int(time.time() - started) + 3
    log = compose("logs", "--no-color", "--no-log-prefix", "--since", f"{seconds}s", "superset", timeout=120)
    lines = []
    for line in output_of(log).splitlines():
        request = ACCESS_LINE.search(line)
        if request is None:
            lines.append(line.strip()[:200])
        elif not request["path"].startswith("/static/"):
            agent = "browser" if "Mozilla" in request["agent"] else request["agent"].split("/")[0]
            lines.append(f"{request['time']} {request['method']} {request['path']} {request['status']} "
                         f"{float(request['took']):.3f}s {agent}")
    return "\n".join(line for line in lines[-25:] if line)


def who_is(stack: Stack, session_id: str) -> tuple[int, str]:
    """Whoever sends this session cookie and nothing else."""
    response = stack.api().get("/api/v1/me/", cookies={"session": session_id})
    return response.status_code, response.json().get("result", {}).get("username", "") if response.ok else ""


def check_session(report: Report, stack: Stack, context, page, username: str) -> None:  # noqa: ANN001
    """The session cookie holds an id only, and logging out really ends the session."""
    cookie = web.session_cookie(context, stack.base)
    value = cookie.get("value", "")
    report.expect("session cookie is a short random id, not the session itself",
                  20 <= len(value) <= 100 and "." not in value, f"{len(value)} characters")
    report.equal("session cookie: HttpOnly", cookie.get("httpOnly"), True)
    report.equal("session cookie: SameSite", cookie.get("sameSite"), "Lax")
    report.equal("session cookie: HTTPS-only exactly when served over https", cookie.get("secure"), stack.https)
    report.equal("the cookie is the login", who_is(stack, value), (200, username))

    started, pages = time.time(), []

    def note_page(response) -> None:  # noqa: ANN001
        if response.request.is_navigation_request() and response.frame == page.main_frame:
            pages.append(f"{response.status} {response.url.split('?')[0]}")

    page.on("response", note_page)
    page.goto(f"{stack.base}/logout/", wait_until="domcontentloaded")
    at_once = who_is(stack, value)
    page.wait_for_timeout(1500)
    page.remove_listener("response", note_page)
    later = who_is(stack, value)
    kept = web.session_cookie(context, stack.base).get("value", "")
    if not report.expect(
            "after logout the same cookie is nobody", at_once[0] == 401 and later[0] == 401,
            f"right after logout it is {at_once}, 1.5 s later {later}. The browser went {' -> '.join(pages)} and is at "
            f"{page.url.split('?')[0]}; its session cookie is "
            f"{'gone' if not kept else 'the same' if kept == value else 'a new one'}. "
            f"Superset's log:\n{superset_log_since(started)}"):
        return
    report.expect("and the browser no longer holds that session id", kept != value)


class HeldBack:
    """A request body whose last part is only sent once `release` is set."""

    def __init__(self, first: bytes, last: bytes, release: threading.Event):
        self.parts, self.size, self.release = [first, last], len(first) + len(last), release

    def __len__(self) -> int:
        return self.size

    def read(self, size: int = -1) -> bytes:
        if not self.parts:
            return b""
        if len(self.parts) == 1:
            self.release.wait(60)
        return self.parts.pop(0)


def check_logout_while_a_request_runs(report: Report, stack: Stack, session_id: str, username: str) -> None:
    """A request that started before the logout and ends after it must not bring the session back.

    The request is held open from this side: Superset has read the session and waits for the rest
    of the request body while the user logs out. (Behind nginx the request only reaches Superset
    once it is complete, so there the check passes without proving much.)
    """
    cookies = {"session": session_id}
    report.equal("signed in again", who_is(stack, session_id), (200, username))
    token = stack.api().get("/api/v1/security/csrf_token/", cookies=cookies).json().get("result", "")
    release, answers = threading.Event(), []

    def slow_request() -> None:
        try:
            response = stack.api().post(
                "/api/v1/chart/data", cookies=cookies, data=HeldBack(b'{"datasource": ', b"{}}", release),
                headers={"Content-Type": "application/json", "X-CSRFToken": token})
            answers.append(response.status_code)
        except Exception as exc:  # noqa: BLE001 - reported below
            answers.append(f"{type(exc).__name__}: {str(exc)[:200]}")

    started = time.time()
    request = threading.Thread(target=slow_request, daemon=True)
    request.start()
    time.sleep(1.5)
    early = list(answers)  # empty: the request is still open
    logout = stack.api().get("/logout/", cookies=cookies).status_code
    after_logout = who_is(stack, session_id)
    release.set()
    request.join(120)
    time.sleep(0.5)
    in_the_end = who_is(stack, session_id)
    report.expect(
        "a request that was still running cannot undo the logout",
        not early and after_logout[0] == 401 and in_the_end[0] == 401,
        f"the held request was answered {early or 'not'} before the logout and {answers} in the end; logout "
        f"answered {logout}; the old cookie was {after_logout} after the logout and {in_the_end} once the request "
        f"had ended. Superset's log:\n{superset_log_since(started)}")


def check_own_login_and_dashboard(report: Report, stack: Stack) -> None:
    with web.chromium() as chromium:
        context = web.new_context(chromium)
        page = context.new_page()
        with report.section("sign in through the login form"):
            web.sign_in(page, stack.base, *stack.admin)
            report.ok("sign in through the login form")
        with report.section("dashboard in the browser"):
            web.judge(report, "dashboard", web.view_dashboard(page, stack.base, "traffic-fa"))
        with report.section("session and logout"):
            check_session(report, stack, context, page, stack.admin[0])
        with report.section("logout while a request is still running"):
            web.sign_in(page, stack.base, *stack.admin)
            check_logout_while_a_request_runs(report, stack, web.session_cookie(context, stack.base).get("value", ""),
                                              stack.admin[0])
        context.close()


def check_host_app(report: Report, stack: Stack) -> None:
    """The demo host application embeds the dashboard for a visitor who never logs in to Superset."""
    wait_for("host app", lambda: requests.get(f"{stack.host_app}/healthz", timeout=5).ok, timeout=180)
    with web.chromium() as chromium:
        context = web.new_context(chromium)
        watch = web.view_host_page(context.new_page(), f"{stack.host_app}/")
        web.judge(report, "embedded in the host app", watch, need_bundle=False, need_font=False)
        report.equal("embedded page answered", watch.statuses.get("embedded"), 200)
        report.note(f"embedded in the host app: Jalali bundle {watch.statuses.get('bundle')}, "
                    f"font {watch.statuses.get('font')}")
        context.close()


def check_embedding_from_other_sites(report: Report, stack: Stack, admin: Api, uuid: str) -> None:
    """Production: only the listed site can embed. The host pages are answered by the test browser."""
    token = admin.guest_token(uuid, [TEHRAN])
    allowed = stack.embed_origins[0]
    with web.chromium() as chromium:
        with report.section("embedded in the allowed site"):
            context = web.new_context(chromium)
            web.serve_host_page(context, allowed, stack.base, uuid, token)
            watch = web.view_host_page(context.new_page(), f"{allowed}/")
            web.judge(report, f"embedded in {allowed}", watch, need_bundle=False, need_font=False)
            report.equal("embedded page answered", watch.statuses.get("embedded"), 200)
            report.note(f"embedded in {allowed}: Jalali bundle {watch.statuses.get('bundle')}, "
                        f"font {watch.statuses.get('font')}")
            context.close()
        with report.section("embedding from a site that is not allowed"):
            other = "https://other.example.test"
            context = web.new_context(chromium)
            web.serve_host_page(context, other, stack.base, uuid, token)
            page = context.new_page()
            watch = web.Watch(page)
            page.goto(f"{other}/", wait_until="domcontentloaded")
            watch.wait_for_charts(page, first=25, quiet=3, longest=40)
            report.expect("a site that is not on the list cannot embed the dashboard",
                          not watch.chart_data and watch.statuses.get("embedded") != 200,
                          f"embedded page answered {watch.statuses.get('embedded')}, chart data {watch.chart_data}")
            report.note(f"not allowed site: embedded page answered {watch.statuses.get('embedded')}; "
                        f"browser said: {[str(violation) for violation in watch.violations[:2]]}")
            context.close()


# --- Keycloak ------------------------------------------------------------------------------------

def keycloak_token(stack: Stack, **grant: str) -> str:
    response = requests.post(f"{stack.keycloak}/realms/superset-demo/protocol/openid-connect/token", timeout=60,
                             data={"client_id": "superset", "client_secret": stack.client_secret, **grant})
    if response.status_code != 200:
        raise AssertionError(f"Keycloak token endpoint answered {response.status_code}: {response.text[:300]}")
    return response.json()["access_token"]


def check_keycloak_api(report: Report, stack: Stack, found: dict) -> None:
    violation = stack.admin_api().find("dataset", "table_name", "violation")

    viewer = stack.api().bearer(keycloak_token(stack, grant_type="password", username="kc-viewer", password="kc-viewer"))
    report.equal("a Keycloak user's token works on the API", viewer.me(), (200, "kc-viewer"))
    report.expect("with the roles mapped from Keycloak (Gamma)", "Gamma" in viewer.roles(), viewer.roles())

    service = stack.api().bearer(keycloak_token(stack, grant_type="client_credentials"))
    report.equal("a service account token works on the API", service.me(), (200, "service-account-superset"))
    report.expect("and is an Admin", "Admin" in service.roles(), service.roles())

    token = keycloak_token(stack, grant_type="password", username="kc-viewer", password="kc-viewer")
    forged = stack.api().bearer(token[:-6] + ("AAAAAA" if not token.endswith("AAAAAA") else "BBBBBB")).get("/api/v1/me/")
    report.expect("a token with a changed signature is refused, and the answer says why",
                  forged.status_code == 401 and "Signature verification failed" in forged.text,
                  f"{forged.status_code} {forged.text[:200]}")

    traffic = stack.api().bearer(keycloak_token(stack, grant_type="password", username="navidahmadian",
                                                password="navidahmadian"))
    report.expect("role superset-traffic becomes TrafficCompanyUser", "TrafficCompanyUser" in traffic.roles(),
                  traffic.roles())
    report.equal("and the company row filter applies to the Keycloak user (Qom only)",
                 traffic.count_rows(violation), found.get("qom"))


def check_keycloak_browser(report: Report, stack: Stack) -> None:
    with web.chromium() as chromium:
        context = web.new_context(chromium)
        page = context.new_page()
        with report.section("sign in through Keycloak"):
            web.sign_in_with_keycloak(page, stack.base, "kc-admin", "kc-admin")
            me = page.request.get(f"{stack.base}/api/v1/me/roles/")
            result = me.json()["result"] if me.ok else {}
            report.equal("signed in through Keycloak as", result.get("username"), "kc-admin")
            report.expect("Keycloak role superset-admin became Admin", "Admin" in result.get("roles", {}),
                          sorted(result.get("roles", {})))
        with report.section("dashboard in the browser"):
            web.judge(report, "dashboard (Keycloak user)", web.view_dashboard(page, stack.base, "traffic-fa"))
        with report.section("session and logout"):
            check_session(report, stack, context, page, "kc-admin")
            # Logging out of Superset must end the Keycloak session too: the next sign-in asks again.
            page.goto(f"{stack.base}/login/keycloak", wait_until="domcontentloaded")
            page.wait_for_timeout(2000)
            asked_again = page.url.startswith(stack.keycloak) and page.locator("#username").count() == 1
            report.expect("logout ended the Keycloak session too (it asks for the password again)", asked_again,
                          page.url.split("?")[0])
        with report.section("logout while a request is still running"):
            web.sign_in_with_keycloak(page, stack.base, "kc-admin", "kc-admin")
            check_logout_while_a_request_runs(report, stack, web.session_cookie(context, stack.base).get("value", ""),
                                              "kc-admin")
        context.close()


# --- production only -------------------------------------------------------------------------------

def compose(*arguments: str, timeout: float = 600):
    return run(["docker", "compose", *arguments], timeout=timeout)


def check_refuses_unsafe_settings(report: Report, stack: Stack) -> None:
    load = ["--entrypoint", "python", stack.image, "-c", "import superset_config"]
    bare = run(["docker", "run", "--rm", *load], timeout=300)
    text = output_of(bare)
    missing = [name for name in ("SUPERSET_SECRET_KEY is not set", "GUEST_TOKEN_JWT_SECRET is not set",
                                 "DATABASE_PASSWORD is not set", "SUPERSET_PUBLIC_URL is not set") if name not in text]
    report.expect("without settings the image refuses to load and names what is missing",
                  bare.returncode == 4 and not missing, f"exit {bare.returncode}, not named: {missing}; {text[-400:]}")

    demo_values = ["-e", "SUPERSET_SECRET_KEY=change-me-demo-secret-key-please-rotate",
                   "-e", "GUEST_TOKEN_JWT_SECRET=demo-guest-token-secret", "-e", "DATABASE_PASSWORD=postgres",
                   "-e", "SUPERSET_PUBLIC_URL=http://localhost:8088"]
    weak = run(["docker", "run", "--rm", *demo_values, *load], timeout=300)
    text = output_of(weak)
    report.expect("the published demo secrets and plain http are refused",
                  weak.returncode == 4 and text.count("published demo value") == 3 and "https://" in text,
                  f"exit {weak.returncode}; {text[-400:]}")

    started = time.monotonic()
    server = run(["docker", "run", "--rm", stack.image], timeout=300)
    seconds = time.monotonic() - started
    report.expect("the web server stops instead of restarting workers forever", server.returncode not in (0, 124),
                  f"exit {server.returncode}")
    report.note(f"web server without settings: exit {server.returncode} after {seconds:.0f} s")


def check_hardening(report: Report, stack: Stack) -> None:
    redirect = requests.get(stack.base.replace("https://", "http://") + "/superset/welcome/", allow_redirects=False,
                            timeout=30)
    report.expect("http is redirected to https by the proxy",
                  redirect.status_code == 301 and redirect.headers.get("Location", "").startswith(stack.base + "/"),
                  f"{redirect.status_code} {redirect.headers.get('Location')}")

    uid = compose("exec", "-T", "superset", "id", "-u")
    report.expect("Superset does not run as root", uid.returncode == 0 and uid.stdout.strip() not in ("", "0"),
                  output_of(uid))
    # A folder the Superset user owns in the image, so only the read-only root filesystem stops this.
    write = compose("exec", "-T", "superset", "sh", "-c", "touch /app/superset/static/assets/probe")
    report.expect("the container's files are read-only", write.returncode != 0, output_of(write))
    for service, port in (("db", "5432"), ("redis", "6379")):
        published = compose("port", service, port)
        address = published.stdout.strip()
        report.expect(f"{service} is not published on the host",
                      published.returncode != 0 or not re.search(r":[1-9]\d*$", address), address)
    bound = compose("port", "superset", "8088").stdout.strip()
    report.expect("Superset listens on 127.0.0.1 only (for the proxy)", bound.startswith("127.0.0.1:"), bound)
    memory = run(["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}"], timeout=120)
    report.note("memory after the tests: " + "; ".join(line for line in memory.stdout.splitlines() if "superset" in line))


def check_backup(report: Report) -> None:
    def sql(statement: str):
        return compose("run", "--rm", "--entrypoint", "psql", "db-backup", "-AtXq", "-v", "ON_ERROR_STOP=1", "-c", statement)

    # One old row in the action log, so that trimming it (LOG_KEEP_DAYS=30 in this run) has work to do.
    sql("INSERT INTO logs (action, dttm) VALUES ('ci-old-row', now() - interval '400 days')")
    made = compose("run", "--rm", "db-backup", "once")
    report.expect("backup job writes a dump", made.returncode == 0 and "backup: wrote" in made.stdout, output_of(made)[-400:])
    left = sql("SELECT count(*) FILTER (WHERE action = 'ci-old-row') || ' old, ' || count(*) || ' in all' FROM logs")
    match = re.search(r"^0 old, (\d+) in all$", left.stdout, re.MULTILINE)
    report.expect("and trims the action log: the old row is gone, the recent ones stay",
                  "removed 1 action log rows older than 30 days" in made.stdout and match and int(match.group(1)) > 0,
                  f"{output_of(made)[-300:]} | left: {output_of(left)[-200:]}")
    restore = ('set -e; file=$(ls -t /backups/superset-*.dump | head -1); createdb ci_restore; '
               'pg_restore --no-owner -d ci_restore "$file"; '
               'psql -d ci_restore -Atc "select \'dashboards=\' || count(*) from dashboards"; dropdb ci_restore')
    restored = compose("run", "--rm", "--entrypoint", "bash", "db-backup", "-c", restore)
    match = re.search(r"dashboards=(\d+)", restored.stdout)
    report.expect("the dump restores into an empty database with its dashboards",
                  restored.returncode == 0 and match and int(match.group(1)) >= 2, output_of(restored)[-400:])
    listing = compose("run", "--rm", "--entrypoint", "bash", "db-backup", "-c", "ls -l /backups | tail -n +2 | wc -l")
    report.note(f"dumps in the backup folder: {listing.stdout.strip()}")


def check_graceful_stop(report: Report) -> None:
    started = time.monotonic()
    stopped = compose("stop", "superset", timeout=120)
    seconds = time.monotonic() - started
    container = compose("ps", "-aq", "superset").stdout.strip()
    code = run(["docker", "inspect", "-f", "{{.State.ExitCode}}", container]).stdout.strip()
    report.expect("the web server shuts down cleanly on SIGTERM (not killed after the grace period)",
                  stopped.returncode == 0 and code == "0" and seconds < 35, f"exit code {code} after {seconds:.0f} s")
    report.note(f"docker compose stop superset: {seconds:.1f} s, exit code {code}")


# --- the three runs ------------------------------------------------------------------------------

def main(mode: str) -> None:
    stack = stack_for(mode)
    report = Report(stack.name)
    found: dict = {}
    try:
        wait_for("Superset", lambda: stack.api().get("/health", timeout=10).status_code == 200, timeout=420)
    except TimeoutError as exc:
        report.fail("Superset answers on /health", exc)
        report.finish()

    with report.section("security headers"):
        check_headers(report, stack)
    with report.section("logins"):
        check_logins(report, stack)
    with report.section("Jalali plugin and font"):
        check_plugin_and_font(report, stack.admin_api())
    with report.section("data, Jalali SQL and row filters"):
        found = check_data(report, stack, stack.admin_api())

    if stack.keycloak:
        with report.section("Keycloak tokens on the API"):
            wait_for("Keycloak", lambda: requests.get(
                f"{stack.keycloak}/realms/superset-demo/.well-known/openid-configuration", timeout=10).ok, timeout=300)
            check_keycloak_api(report, stack, found)
        with report.section("Keycloak in the browser"):
            check_keycloak_browser(report, stack)
    else:
        with report.section("browser"):
            check_own_login_and_dashboard(report, stack)

    if stack.host_app:
        with report.section("embedded in the host app"):
            check_host_app(report, stack)

    if mode == "production":
        with report.section("embedding from other sites"):
            check_embedding_from_other_sites(report, stack, stack.admin_api(), found["uuid"])
        with report.section("unsafe settings are refused"):
            check_refuses_unsafe_settings(report, stack)
        with report.section("container hardening"):
            check_hardening(report, stack)
        with report.section("backup and restore"):
            check_backup(report)

    with report.section("login rate limit"):
        check_rate_limit(report, stack)
    if mode == "production":
        with report.section("graceful stop"):
            check_graceful_stop(report)
    report.finish()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "")
