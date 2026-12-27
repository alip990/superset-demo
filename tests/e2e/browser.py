"""Browser side of the end-to-end checks (Playwright, headless Chromium).

What a person would notice is checked here: can I sign in, does the dashboard fill with data,
does the browser block anything because of the Content-Security-Policy, does the Jalali plugin
arrive, is the dashboard really embedded in another site.
"""
from __future__ import annotations

import base64
import contextlib
from typing import Iterator
from urllib.parse import urlsplit

from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

from common import REPO, Report

# Requests the policy is meant to stop: Superset's telemetry pixel. Seeing it blocked is the proof.
BLOCKED_ON_PURPOSE = ("scarf.sh",)

# A 1x1 transparent PNG, answered in place of every map tile so the tests never load the
# public OpenStreetMap server.
TILE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)

# Reports every policy violation on the console in a fixed form, whatever wording Chromium uses.
REPORT_VIOLATIONS = """
document.addEventListener('securitypolicyviolation', (e) => {
  console.warn('CSPV|' + e.effectiveDirective + '|' + e.blockedURI + '|' + e.documentURI);
});
"""


class Watch:
    """Everything of interest that happened in one page, frames included."""

    def __init__(self, page: Page):
        self.chart_data: list[int] = []  # status of every chart data answer
        self.statuses: dict[str, int] = {}  # "bundle", "font", "embedded" -> status
        self.server_errors: list[str] = []
        self.client_errors: list[str] = []
        self.violations: list[str] = []
        self.page_errors: list[str] = []
        page.on("response", self._response)
        page.on("console", self._console)
        page.on("pageerror", lambda error: self.page_errors.append(str(error)[:200]))

    def _response(self, response) -> None:  # noqa: ANN001
        url, status = response.url, response.status
        path = urlsplit(url).path
        if "/api/v1/chart/data" in path:
            self.chart_data.append(status)
        if "/superset-jalali/static/" in path and path.endswith(".js"):
            self.statuses["bundle"] = status
        if path.endswith("Vazirmatn-Variable.woff2"):
            self.statuses["font"] = status
        if "/embedded/" in path:
            self.statuses["embedded"] = status
        if status >= 500:
            self.server_errors.append(f"{status} {response.request.method} {path}")
        elif status >= 400:
            self.client_errors.append(f"{status} {response.request.method} {path}")

    def _console(self, message) -> None:  # noqa: ANN001
        text = message.text
        if text.startswith("CSPV|"):
            _, directive, blocked, document = (text.split("|", 3) + ["", "", ""])[:4]
            self.violations.append(f"{directive} blocked {blocked or 'inline'} on {urlsplit(document).path or document}")
        elif "Content Security Policy" in text or "Content-Security-Policy" in text:
            self.violations.append(text[:300])

    def unexpected_violations(self) -> list[str]:
        found = [v for v in self.violations if not any(host in v for host in BLOCKED_ON_PURPOSE)]
        return list(dict.fromkeys(found))

    def blocked_on_purpose(self) -> int:
        return sum(1 for v in self.violations if any(host in v for host in BLOCKED_ON_PURPOSE))

    def wait_for_charts(self, page: Page, *, first: float = 120, quiet: float = 6, longest: float = 240) -> None:
        """Wait for the first chart data answer, then until no new one has arrived for `quiet` seconds."""
        waited, step = 0.0, 0.5
        while not self.chart_data and waited < first:
            page.wait_for_timeout(step * 1000)
            waited += step
        seen, calm = len(self.chart_data), 0.0
        while calm < quiet and waited < longest:
            page.wait_for_timeout(step * 1000)
            waited += step
            calm = calm + step if len(self.chart_data) == seen else 0.0
            seen = len(self.chart_data)
        with contextlib.suppress(Exception):
            page.wait_for_load_state("networkidle", timeout=30_000)


def judge(report: Report, what: str, watch: Watch, *, need_bundle: bool = True, need_font: bool = True) -> None:
    """The checks every dashboard view has to pass."""
    good = [status for status in watch.chart_data if status == 200]
    report.expect(f"{what}: charts received their data", good and len(good) == len(watch.chart_data),
                  f"chart data answers: {watch.chart_data or 'none'}")
    report.expect(f"{what}: nothing blocked by the Content-Security-Policy", not watch.unexpected_violations(),
                  "; ".join(watch.unexpected_violations())[:900])
    report.expect(f"{what}: no server errors", not watch.server_errors, "; ".join(watch.server_errors[:8]))
    if need_bundle:
        report.equal(f"{what}: Jalali plugin bundle loaded", watch.statuses.get("bundle"), 200)
    if need_font:
        report.equal(f"{what}: Vazirmatn font served by Superset itself", watch.statuses.get("font"), 200)
    report.note(f"{what}: {len(watch.chart_data)} chart data answers, "
                f"{watch.blocked_on_purpose()} telemetry requests blocked on purpose, "
                f"{len(watch.client_errors)} answers 4xx {sorted(set(watch.client_errors))[:6]}, "
                f"{len(watch.page_errors)} script errors {watch.page_errors[:2]}")


@contextlib.contextmanager
def chromium() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        # Software rendering, so the map charts get a WebGL context on a machine without a GPU.
        browser = playwright.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader",
                                                   "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"])
        try:
            yield browser
        finally:
            browser.close()


def new_context(browser: Browser) -> BrowserContext:
    """A fresh browser profile: no cookies, test certificate accepted, map tiles answered locally."""
    context = browser.new_context(ignore_https_errors=True, locale="en-US",
                                  viewport={"width": 1600, "height": 1200})
    context.set_default_timeout(60_000)
    context.set_default_navigation_timeout(120_000)
    context.add_init_script(REPORT_VIOLATIONS)
    context.route("https://tile.openstreetmap.org/**",
                  lambda route: route.fulfill(status=200, content_type="image/png", body=TILE))
    return context


def sign_in(page: Page, base: str, username: str, password: str) -> None:
    """Superset's own login form."""
    page.goto(f"{base}/login/", wait_until="domcontentloaded")
    page.locator('input[data-test="username-input"], [data-test="username-input"] input').first.fill(username)
    page.locator('input[data-test="password-input"], [data-test="password-input"] input').first.fill(password)
    page.locator('[data-test="login-button"]').first.click()
    page.wait_for_url(lambda url: "/login" not in urlsplit(url).path, timeout=120_000)


def sign_in_with_keycloak(page: Page, base: str, username: str, password: str) -> None:
    """The "Sign in with Keycloak" path: Superset sends the browser to Keycloak and gets it back."""
    page.goto(f"{base}/login/keycloak", wait_until="domcontentloaded")
    page.locator("#username").fill(username)
    page.locator("#password").fill(password)
    page.locator("#kc-login").click()
    page.wait_for_url(lambda url: url.startswith(base) and "/login" not in urlsplit(url).path
                      and "oauth-authorized" not in url, timeout=120_000)


def session_cookie(context: BrowserContext, base: str) -> dict:
    for cookie in context.cookies(base):
        if cookie["name"] == "session":
            return cookie
    return {}


def view_dashboard(page: Page, base: str, slug: str) -> Watch:
    """Open a dashboard, wait for its charts, then visit its other tabs."""
    watch = Watch(page)
    page.goto(f"{base}/superset/dashboard/{slug}/", wait_until="domcontentloaded")
    watch.wait_for_charts(page)
    with contextlib.suppress(Exception):  # tabs are a bonus: more chart types under the policy
        tabs = page.locator('.dashboard-component-tabs [role="tab"]')
        for index in range(1, min(tabs.count(), 6)):
            tabs.nth(index).click(timeout=10_000)
            watch.wait_for_charts(page, first=20, quiet=4, longest=90)
    return watch


def view_host_page(page: Page, url: str) -> Watch:
    """Open a page of another site that embeds the dashboard."""
    watch = Watch(page)
    page.goto(url, wait_until="domcontentloaded")
    watch.wait_for_charts(page, first=90)
    return watch


def serve_host_page(context: BrowserContext, origin: str, superset: str, dashboard_uuid: str, token: str) -> None:
    """Make `origin` answer like an application that embeds the dashboard with the official SDK.

    No server is needed: the browser's requests to that address are answered here. The page is
    the same call embed-app/index.html makes.
    """
    sdk = (REPO / "embed-app" / "static" / "embedded-sdk-0.3.0.js").read_text(encoding="utf-8")
    html = f"""<!doctype html>
<meta charset="utf-8"><title>host application</title>
<style>html, body {{ margin: 0; height: 100%; }} #dashboard {{ height: 100vh; }}
#dashboard iframe {{ width: 100%; height: 100%; border: 0; }}</style>
<div id="dashboard"></div>
<script src="/sdk.js"></script>
<script>
  supersetEmbeddedSdk.embedDashboard({{
    id: "{dashboard_uuid}",
    supersetDomain: "{superset}",
    mountPoint: document.getElementById("dashboard"),
    fetchGuestToken: async () => "{token}",
    dashboardUiConfig: {{hideTitle: false, filters: {{visible: true, expanded: true}}}},
  }});
</script>
"""

    def answer(route) -> None:  # noqa: ANN001
        if urlsplit(route.request.url).path == "/sdk.js":
            route.fulfill(status=200, content_type="text/javascript", body=sdk)
        else:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

    context.route(f"{origin}/**", answer)
