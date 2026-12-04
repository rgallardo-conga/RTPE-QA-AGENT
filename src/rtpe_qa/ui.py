"""Pronto UI browser suite: Python Playwright on the installed Microsoft Edge (channel msedge: no browser download).

User decision 2026-11-28 (D4): one interactive sign-in in a headed browser the agent opens (`rtpe-qa ui login`); the
storage state and the app's sessionStorage stay in .tmp/ui-auth/<realm>.json and <realm>.session.json (git-ignored).
They are credentials: never printed, logged, copied or attached; only their presence and age are reported. The sign-in
is detected from the app's own API calls (a 200 that needs a signed-in user), whatever carries the session (a cookie or
a token in browser storage). Everything the browser writes stays inside the agent's folder (rule 8): profile and temp
files under .tmp/ui-profile and .tmp/ui-temp, screenshots and reports under runs/<tag>/ui.

`rtpe-qa ui run` (headless) opens the Lookup page with the saved sign-in and checks: the page stays on the app (not sent
back to the login), the app's own API calls answer 200 (signed in), /api/menus has 'lookups', the gateway table list
the page loads (/api/gateway/lookup; a known 5xx of the tenant is reported as known), optional table names on the page,
console errors and failed requests. Metrics: navigation timings (DOMContentLoaded, load), request counts, the slowest
API calls.
"""

from __future__ import annotations

import json
import os
import subprocess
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


SIGNED_IN_CALLS = ("/api/user", "/api/menus", "/api/resources")  # app calls that answer 200 only for a signed-in user


def signed_in(paths_ok: list[str]) -> bool:
    """The app itself got a 200 from an API call that needs a signed-in user (whatever carries its session: a cookie or a
    token the app keeps in browser storage)."""
    return any(p in SIGNED_IN_CALLS or p.startswith("/api/gateway/") for p in paths_ok)


def session_path(realm: str) -> Path:
    return auth_path(realm).with_suffix(".session.json")


def restore_script(origin: str, data: dict[str, str]) -> str:
    """An init script that puts the saved sessionStorage back for the app's origin only (Playwright's storage state keeps
    cookies and localStorage, not sessionStorage)."""
    return (f"if (location.origin === {json.dumps(origin)}) {{ const s = {json.dumps(data)}; "
            "for (const [k, v] of Object.entries(s)) { try { sessionStorage.setItem(k, v); } catch (e) {} } }")


def _save(page: Any, context: Any, realm: str, origin: str) -> None:
    context.storage_state(path=str(auth_path(realm)))
    try:
        data = page.evaluate("JSON.stringify(Object.fromEntries(Object.entries(sessionStorage)))")
    except Exception:
        data = "{}"
    session_path(realm).write_text(json.dumps({"origin": origin, "sessionStorage": json.loads(data or "{}")}),
                                   encoding="utf-8")


def login(realm: str, *, timeout_s: float = 300.0, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Open a headed Edge on the Lookup page and wait until the user has signed in: the app's own API calls answer 200
    (or the page's /api/user does), then save the storage state and the app's sessionStorage. Nothing is typed by the
    agent: the user signs in."""
    target = resolve_target(realm, suite="health", env=env or {})
    _keep_writes_local(target.realm)
    sync_playwright = _playwright()
    url = base_url(target)
    started = time.monotonic()
    ok_paths: list[str] = []
    print(f"Edge opens on {url}{PAGE}: sign in there (waiting up to {timeout_s:.0f} s).", flush=True)
    with sync_playwright() as p:
        # A plain Edge (no automation flags) with its own profile inside the repo, driven over the debugging port:
        # a Playwright-launched Edge was killed a second after landing on the app (2026-12-03).
        edge = _edge_path()
        profile = auth_path(target.realm).parent / "edge-login-profile"
        profile.mkdir(parents=True, exist_ok=True)
        port = 9223
        proc = subprocess.Popen([edge, f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                                 "--no-first-run", "--no-default-browser-check", "about:blank"])
        browser = None
        for _ in range(40):
            try:
                browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
                break
            except Exception:
                time.sleep(0.5)
        if browser is None:
            proc.terminate()
            raise GuardError("could not connect to the Edge debugging port")
        try:
            context = browser.contexts[0]
            page = context.new_page()  # never reuse the startup tab: Edge may swap or close it while it starts
            context.on("response", lambda r: ok_paths.append(_path_only(r.url))
                       if r.url.startswith(url) and r.status == 200 and _path_only(r.url).startswith("/api/") else None)
            events: list[str] = []  # diagnosis only: host and path of navigations, and what closed (no query, no token)

            def _note(what: str) -> None:
                events.append(f"{round(time.monotonic() - started)}s {what}")

            def _watch(pg: Any) -> None:
                pg.on("close", lambda _p: _note("tab closed"))
                pg.on("crash", lambda _p: _note("tab crashed"))
                pg.on("pageerror", lambda e: _note(f"page error {str(e)[:80]}"))
                pg.on("framenavigated", lambda f: app_seen.append(True) if f == pg.main_frame
                      and f.url.startswith(url) else None)
                pg.on("framenavigated", lambda f: _note(f"nav {urlsplit(f.url).netloc}{urlsplit(f.url).path}")
                      if f == pg.main_frame else None)

            app_seen: list[bool] = []
            for known in context.pages:
                _watch(known)
            context.on("page", lambda pg: (_note("new tab"), _watch(pg)))
            context.on("close", lambda _c: _note("context closed"))
            browser.on("disconnected", lambda _b: _note("browser disconnected"))
            keep_alive = context.new_page()  # Edge exits with its last tab: the app tab closes itself after sign-in
            page.goto(url + PAGE, wait_until="domcontentloaded", timeout=60_000)
            early_saved = False
            try:
                while time.monotonic() - started < timeout_s:
                    # the sign-in may open another tab or close the first one: follow the last tab still open
                    open_pages = [pg for pg in context.pages if not pg.is_closed()]
                    if not open_pages:
                        raise RuntimeError("all Edge tabs closed")
                    at_app = [pg for pg in open_pages if pg.url.startswith(url)]
                    others = [pg for pg in open_pages if pg is not keep_alive]
                    page = (at_app or others or open_pages)[-1]
                    if app_seen and not any(pg.url.startswith(url) for pg in open_pages):
                        _note("app tab gone: reopening the app in the kept tab")
                        keep_alive.goto(url + PAGE, wait_until="domcontentloaded", timeout=60_000)
                        app_seen.clear()
                        page = keep_alive
                    try:
                        if page.url.startswith(url) and not early_saved:
                            # Edge has closed itself a second after landing on the app: save what exists right away
                            _save(page, context, target.realm, url)
                            early_saved = True
                            _note("early save at app origin")
                        if page.url.startswith(url) and (signed_in(ok_paths) or _probe(page) == 200):
                            page.wait_for_timeout(3000)  # let the app finish storing its session
                            _save(page, context, target.realm, url)
                            return {"realm": target.realm, "signed_in": True,
                                    "waited_s": round(time.monotonic() - started),
                                    "path": str(auth_path(target.realm).relative_to(root()))}
                        page.wait_for_timeout(300)
                    except Exception as tab_exc:  # a helper tab (the sign-in's permission dialog) closed mid-wait
                        if "closed" not in str(tab_exc).lower():
                            raise
                        time.sleep(0.5)  # the loop picks another open tab, or ends if none is left
            except Exception as exc:  # the user (or the login flow) closed the window before sign-in finished
                if "closed" not in str(exc).lower():
                    raise
                return {"realm": target.realm, "signed_in": False, "waited_s": round(time.monotonic() - started),
                        "api_200_seen": sorted(set(ok_paths))[:10], "events": events[-15:],
                        "early_saved": early_saved, "path": str(auth_path(target.realm).relative_to(root())),
                        "note": "the Edge window was closed before sign-in finished; keep it open until this "
                                f"command ends, then run `rtpe-qa ui login --realm {realm}` again"}
            return {"realm": target.realm, "signed_in": False, "waited_s": round(time.monotonic() - started),
                    "api_200_seen": sorted(set(ok_paths))[:10], "events": events[-15:],
                    "open_tabs": [f"{urlsplit(pg.url).netloc}{urlsplit(pg.url).path}"
                                  for pg in context.pages if not pg.is_closed()],
                    "note": f"no signed-in API call within {timeout_s:.0f} s; run `rtpe-qa ui login --realm {realm}` again"}
        finally:
            try:
                browser.close()
            except Exception:
                pass
            proc.terminate()


def _edge_path() -> str:
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if base:
            candidate = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if candidate.exists():
                return str(candidate)
    raise GuardError("msedge.exe not found")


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
    responses: list[Any] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=not headed)
        try:
            context = browser.new_context(storage_state=str(path))
            saved = session_path(target.realm)
            if saved.is_file():  # the app's sessionStorage, back for its origin only (never printed)
                data = json.loads(saved.read_text(encoding="utf-8"))
                context.add_init_script(script=restore_script(data.get("origin") or url, data.get("sessionStorage") or {}))
            page = context.new_page()
            page.on("console", lambda m: result.console_errors.append(m.text[:300]) if m.type == "error" else None)

            def on_response(resp: Any) -> None:
                rpath = _path_only(resp.url)
                if resp.url.startswith(url) and rpath.startswith("/api/"):
                    timing = resp.request.timing or {}
                    api.append({"path": rpath, "status": resp.status,
                                "ms": round(timing.get("responseEnd", -1)) if timing.get("responseEnd", -1) >= 0 else None})
                    responses.append(resp)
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
                ok_paths = [a["path"] for a in api if a["status"] == 200]
                result.check("page:api_signed_in", signed_in(ok_paths),
                             f"{len(ok_paths)} app API call(s) answered 200" if ok_paths else
                             "no app API call answered 200: the saved sign-in may have expired (rtpe-qa ui login)")
                menus = [r for r in responses if _path_only(r.url) == "/api/menus"]
                if menus:
                    try:
                        ids = [i.get("id") for i in (menus[-1].json().get("items") or [])]
                    except Exception:
                        ids = []
                    result.check("bff:/api/menus", menus[-1].status == 200 and "lookups" in ids,
                                 f"{menus[-1].status}, menu ids {ids}")
                else:
                    result.notes.append("the page did not call /api/menus")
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
