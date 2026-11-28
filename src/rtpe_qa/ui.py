"""Pronto UI browser suite: Python Playwright on the installed Microsoft Edge (channel msedge: no browser download).

User decision 2026-11-28 (D4): one interactive sign-in in a headed browser the agent opens (`rtpe-qa ui login`); the
storage state stays in .tmp/ui-auth/<realm>.json (git-ignored). It is a credential: never printed, logged, copied or
attached; only its presence and age are reported. Everything the browser writes stays inside the agent's folder
(rule 8): profile and temp files under .tmp/ui-profile and .tmp/ui-temp, screenshots and reports under runs/<tag>/ui.

`rtpe-qa ui run` (headless) opens the Lookup page with the saved sign-in and checks: the page stays on the app (not sent
back to the login), the BFF answers from the page (/api/version, /api/menus with 'lookups'), the gateway table list the
page loads (/api/gateway/lookup; a known 5xx of the tenant is reported as known), optional table names on the page,
console errors and failed requests. Metrics: navigation timings (DOMContentLoaded, load), request counts, the slowest
API calls.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import catalog
from .target import GuardError, Target, resolve_target

PAGE = "/lookup"
SIGNED_IN_PROBE = "/api/user"  # answers 200 from the page once the browser session is signed in


def root() -> Path:
    return catalog.root()


def auth_path(realm: str) -> Path:
    return root() / ".tmp" / "ui-auth" / f"{realm}.json"


def base_url(target: Target) -> str:
    hosts = catalog.load("realms")["hosts"]
    host = (hosts.get("host_name_overrides") or {}).get("prontoui", "prontoui")
    return f"https://{host}.{target.realm}.{target.cloud}.com"


def _local_dirs(realm: str) -> dict[str, Path]:
    base = root() / ".tmp"
    dirs = {"temp": base / "ui-temp", "profile": base / "ui-profile" / realm, "auth": auth_path(realm).parent}
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    return dirs


def _keep_writes_local(realm: str) -> None:
    """The Playwright driver and the browser write temp files: point them into .tmp (rule 8)."""
    temp = str(_local_dirs(realm)["temp"])
    for var in ("TEMP", "TMP", "TMPDIR"):
        os.environ[var] = temp
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(root() / ".tmp" / "ms-playwright"))


def status(realm: str) -> dict[str, Any]:
    """Whether a saved sign-in exists and how old it is (never its content)."""
    path = auth_path(realm)
    if not path.is_file():
        return {"realm": realm, "signed_in": False, "path": str(path.relative_to(root()))}
    age_h = (time.time() - path.stat().st_mtime) / 3600
    return {"realm": realm, "signed_in": True, "path": str(path.relative_to(root())), "age_hours": round(age_h, 1)}


def _playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # optional extra
        raise GuardError("The UI suite needs the optional extra: `uv sync --extra ui` (Python Playwright).") from exc
    return sync_playwright


def login(realm: str, *, timeout_s: float = 300.0, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Open a headed Edge on the Lookup page and wait until the user has signed in (the page's own /api/user answers
    200), then save the storage state. Nothing is typed by the agent: the user signs in."""
    target = resolve_target(realm, suite="health", env=env or {})
    _keep_writes_local(target.realm)
    sync_playwright = _playwright()
    url = base_url(target)
    started = time.monotonic()
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=False)
        try:
            context = browser.new_context()
            page = context.new_page()
            page.goto(url + PAGE, wait_until="domcontentloaded", timeout=60_000)
            while time.monotonic() - started < timeout_s:
                if page.url.startswith(url) and _probe(page) == 200:
                    context.storage_state(path=str(auth_path(target.realm)))
                    return {"realm": target.realm, "signed_in": True, "waited_s": round(time.monotonic() - started),
                            "path": str(auth_path(target.realm).relative_to(root()))}
                page.wait_for_timeout(2000)
            return {"realm": target.realm, "signed_in": False, "waited_s": round(time.monotonic() - started),
                    "note": f"nobody signed in within {timeout_s:.0f} s; run `rtpe-qa ui login --realm {realm}` again"}
        finally:
            browser.close()


def _probe(page: Any) -> int | None:
    try:
        return page.evaluate(f"fetch('{SIGNED_IN_PROBE}', {{credentials: 'include'}}).then(r => r.status).catch(() => null)")
    except Exception:  # navigation in progress (the login redirects)
        return None


@dataclass
class UiResult:
    realm: str
    url: str
    checks: list[dict[str, Any]] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    console_errors: list[str] = field(default_factory=list)
    failed_requests: list[dict[str, Any]] = field(default_factory=list)
    screenshots: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "", known: str | None = None) -> None:
        self.checks.append({"check": name, "ok": bool(ok), "detail": detail, **({"known": known} if known else {})})

    @property
    def passed(self) -> bool:
        return all(c["ok"] for c in self.checks)


def _path_only(url: str) -> str:
    parts = urlsplit(url)
    return parts.path  # no query string, no host: nothing secret is logged


def _known(target: Target, path: str) -> str | None:
    tenant = target.service_account.tenant_id
    for entry in catalog.load("verified-behavior") or []:
        for known in entry.get("known_failures") or []:
            if known.get("service") == "prontoui" and path.endswith(known.get("path", "\0")) and known.get("tenant") == tenant:
                return entry["id"]
    return None


def run(realm: str, *, out_dir: Path, expect_tables: list[str] | None = None, headed: bool = False,
        env: dict[str, str] | None = None, timeout_s: float = 60.0, service_account: str | None = None,
        cloud: str | None = None) -> UiResult:
    target = resolve_target(realm, suite="health", service_account=service_account, cloud=cloud, env=env or {})
    path = auth_path(target.realm)
    if not path.is_file():
        raise GuardError(f"No saved sign-in for {target.realm}: run `rtpe-qa ui login --realm {realm}` (a headed Edge opens; "
                         "you sign in once).")
    _keep_writes_local(target.realm)
    sync_playwright = _playwright()
    url = base_url(target)
    result = UiResult(target.realm, url + PAGE)
    out_dir.mkdir(parents=True, exist_ok=True)
    api: list[dict[str, Any]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=not headed)
        try:
            context = browser.new_context(storage_state=str(path))
            page = context.new_page()
            page.on("console", lambda m: result.console_errors.append(m.text[:300]) if m.type == "error" else None)

            def on_response(resp: Any) -> None:
                rpath = _path_only(resp.url)
                if resp.url.startswith(url) and rpath.startswith("/api/"):
                    timing = resp.request.timing or {}
                    api.append({"path": rpath, "status": resp.status,
                                "ms": round(timing.get("responseEnd", -1)) if timing.get("responseEnd", -1) >= 0 else None})
                if resp.status >= 400:
                    result.failed_requests.append({"path": rpath, "status": resp.status, "host": urlsplit(resp.url).hostname})

            page.on("response", on_response)
            started = time.monotonic()
            page.goto(url + PAGE, wait_until="domcontentloaded", timeout=timeout_s * 1000)
            try:
                page.wait_for_load_state("networkidle", timeout=timeout_s * 1000)
            except Exception:
                result.notes.append(f"the page did not reach network idle within {timeout_s:.0f} s")
            result.metrics["open_ms"] = round((time.monotonic() - started) * 1000)
            on_app = page.url.startswith(url)
            result.check("page:signed_in", on_app, f"landed on {_path_only(page.url) if on_app else urlsplit(page.url).hostname}"
                         + ("" if on_app else ": the saved sign-in expired, run `rtpe-qa ui login` again"))
            shot = out_dir / "lookup.png"
            page.screenshot(path=str(shot), full_page=True)
            result.screenshots.append(str(shot.relative_to(root())))
            if on_app:
                nav = page.evaluate("JSON.stringify(performance.getEntriesByType('navigation')[0] || {})")
                nav = json.loads(nav or "{}")
                result.metrics["dom_content_loaded_ms"] = round(nav.get("domContentLoadedEventEnd", 0))
                result.metrics["load_ms"] = round(nav.get("loadEventEnd", 0))
                result.metrics["title"] = page.title()
                for probe in ("/api/version", "/api/menus"):
                    got = page.evaluate(f"fetch('{probe}', {{credentials: 'include'}}).then(async r => ({{status: r.status, "
                                        f"body: await r.text()}})).catch(e => ({{status: null, body: String(e)}}))")
                    ok = got.get("status") == 200
                    detail = f"{got.get('status')}"
                    if ok and probe == "/api/menus":
                        ids = [i.get("id") for i in (json.loads(got["body"]).get("items") or [])]
                        ok = "lookups" in ids
                        detail += f", menu ids {ids}"
                    result.check(f"bff:{probe}", ok, detail)
                lists = [a for a in api if a["path"].endswith("/gateway/lookup")]
                if lists:
                    last = lists[-1]
                    known = _known(target, "/gateway/lookup") if last["status"] >= 500 else None
                    result.check("page:lookup_list", last["status"] == 200 or bool(known),
                                 f"/api/gateway/lookup answered {last['status']}", known=known)
                else:
                    result.notes.append("the page did not call /api/gateway/lookup")
                text = page.inner_text("body")
                for name in expect_tables or []:
                    result.check(f"page:table:{name}", name in text, "shown on the Lookup page" if name in text else "not on the page")
        finally:
            browser.close()
    result.metrics["api_calls"] = len(api)
    result.metrics["api_failed"] = sum(1 for a in api if a["status"] >= 400)
    result.metrics["slowest_api"] = sorted([a for a in api if a["ms"] is not None], key=lambda a: -a["ms"])[:5]
    result.check("console:errors", not result.console_errors, f"{len(result.console_errors)} console error(s)")
    report = {"realm": result.realm, "url": result.url, "passed": result.passed, "checks": result.checks,
              "metrics": result.metrics, "console_errors": result.console_errors[:20],
              "failed_requests": result.failed_requests[:50], "screenshots": result.screenshots, "notes": result.notes}
    (out_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return result
