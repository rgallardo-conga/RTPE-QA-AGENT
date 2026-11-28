"""Pronto UI (BFF) read tools: the static reads the UI loads first (/version, /webanalytics/config, /menus, /resources),
the gateway lookup list and the gateway node search, each with content checks (functional) and, for the gateway, waits
for objects of this session (e2e: create through the services, see them through the BFF).

A 5xx that catalog/verified-behavior.yaml lists as a known failure for the tenant (known_failures) is reported as known,
not as a failure: /gateway/lookup answers 500 for Control Developers (lookup-list-500-control-developers) and 200 for
RTPE-EC and RTPE-EC-3 (qa2 2026-11-28).
"""

from __future__ import annotations

import re
from typing import Any

from .. import catalog
from .common import must
from .core import Outcome, Param, ToolContext, ToolSpec

COMMIT = re.compile(r"^[0-9a-f]{40}$")


def known_failure(ctx: ToolContext, service: str, path: str) -> str | None:
    """The verified-behavior id that lists this route as a known failure for the session's tenant."""
    tenant = ctx.client.target.service_account.tenant_id
    for entry in catalog.load("verified-behavior") or []:
        for known in entry.get("known_failures") or []:
            if known.get("tenant") == tenant and known.get("service") == service and path.endswith(known.get("path", "\0")):
                return entry["id"]
    return None


def _read(ctx: ToolContext, key: str, label: str, *, path: dict | None = None, query: dict | None = None,
          route: str = "") -> Outcome | None:
    """One read; a known 5xx of the tenant is recorded as known (check passes with the finding id), anything else
    unexpected fails the tool. Returns the outcome when the answer is usable (2xx)."""
    known = known_failure(ctx, key.partition(".")[0], route)
    out = ctx.call(key, path=path, query=query, expect=(200,), known=known)
    if out.dry:
        return out
    if out.ok:
        return out
    if known and out.status and out.status >= 500:
        ctx.check(f"{label}:known", True, f"{out.status} is a known failure for this tenant ({known})")
        ctx.output("known", known)
        return None
    must(ctx, out, label)
    return None


def _version(ctx: ToolContext) -> None:
    out = _read(ctx, "prontoui.getVersion", "version", route="/version")
    if out is None or out.dry or not isinstance(out.data, dict):
        return
    data = out.data
    ctx.output("version", {k: data.get(k) for k in ("application", "version", "gitCommit")})
    ctx.check("version:application", bool(data.get("application")), f"application {data.get('application')!r}")
    ctx.check("version:version", bool(data.get("version")), f"version {data.get('version')!r}")
    ctx.check("version:gitCommit", bool(COMMIT.match(str(data.get("gitCommit") or ""))), f"gitCommit {data.get('gitCommit')!r}")
    if ctx.params["expect_commit"]:
        ctx.check("version:same_build", data.get("gitCommit") == ctx.params["expect_commit"],
                  f"{data.get('gitCommit')} vs expected {ctx.params['expect_commit']}")


def _analytics(ctx: ToolContext) -> None:
    out = _read(ctx, "prontoui.getAnalyticsConfiguration", "analytics", route="/webanalytics/config")
    if out is None or out.dry or not isinstance(out.data, dict):
        return
    data = out.data
    ctx.output("analytics", data)
    ctx.check("analytics:tracking", isinstance(data.get("tracking"), bool), f"tracking {data.get('tracking')!r}")
    ctx.check("analytics:trackingIds", isinstance(data.get("trackingIds"), dict), f"trackingIds {type(data.get('trackingIds')).__name__}")
    if ctx.params["expect_tracking"] is not None:
        ctx.check("analytics:expected", data.get("tracking") is ctx.params["expect_tracking"],
                  f"tracking {data.get('tracking')} vs expected {ctx.params['expect_tracking']}")


def _menus(ctx: ToolContext) -> None:
    out = _read(ctx, "prontoui.getMenus", "menus", route="/menus")
    if out is None or out.dry:
        return
    items = (out.data or {}).get("items") if isinstance(out.data, dict) else None
    ids = [str(i.get("id")) for i in items or [] if isinstance(i, dict)]
    ctx.output("menu_ids", ids)
    ctx.check("menus:items", bool(ids), f"{len(ids)} menu items")
    for want in ctx.params["expect_ids"] or []:
        ctx.check(f"menus:{want}", want in ids, f"menu ids {ids}")


def _resources(ctx: ToolContext) -> None:
    out = _read(ctx, "prontoui.getResources", "resources", route="/resources")
    if out is None or out.dry:
        return
    res = (out.data or {}).get("resources") if isinstance(out.data, dict) else None
    res = res if isinstance(res, dict) else {}
    ignored = set(ctx.params["ignore_empty"] or [])
    empty = [k for k, v in res.items() if (not isinstance(v, str) or not v.strip()) and k not in ignored]
    ctx.output("count", len(res))
    ctx.output("bytes", out.size)
    ctx.check("resources:count", len(res) >= ctx.params["min_keys"], f"{len(res)} keys, expected at least {ctx.params['min_keys']}")
    ctx.check("resources:non_empty", not empty, f"{len(empty)} empty values: {', '.join(empty[:5])}" if empty else "every value is text")
    for key in ctx.params["expect_keys"] or []:
        ctx.check(f"resources:{key}", key in res, f"value {res.get(key)!r}")


def _names(data: Any) -> list[str]:
    items = data if isinstance(data, list) else (data.get("data") or data.get("items") or []) if isinstance(data, dict) else []
    return [str(i.get("name")) for i in items if isinstance(i, dict) and i.get("name") is not None]


def _lookups(ctx: ToolContext) -> None:
    """The gateway table list; with expect_names (tables of this session), read until they are listed (e2e)."""
    p = ctx.params
    want = [str(n) for n in p["expect_names"] or []]
    if want:
        out = ctx.poll("prontoui", "prontoui.getLookups", timeout_s=p["timeout_s"], label="tables listed",
                       until=lambda o: o.status == 200 and set(want) <= set(_names(o.data)))
        if out is not None and out.status and out.status >= 500:
            known = known_failure(ctx, "prontoui", "/gateway/lookup")
            if known:
                ctx.output("known", known)
                ctx.note(f"/gateway/lookup answered {out.status}: known failure for this tenant ({known}); use an EC account")
        if out is not None:
            ctx.output("listed", sorted(set(want) & set(_names(out.data))))
        return
    out = _read(ctx, "prontoui.getLookups", "lookups", route="/gateway/lookup")
    if out is None or out.dry:
        return
    names = _names(out.data)
    ctx.output("count", len(names))
    ctx.check("lookups:list", isinstance(out.data, list), f"{len(names)} tables")


def _search(ctx: ToolContext) -> None:
    """Gateway node search through an indexed hierarchy (DIM-010006 until it is indexed, like the dimension search)."""
    p = ctx.params
    path, query = {"dimensionName": p["dimension"]}, {"q": p["q"]}
    if p["wait_s"]:
        out = ctx.poll("prontoui", "prontoui.searchSimpleQueryString", path=path, query=query, timeout_s=p["wait_s"],
                       label="search hits", until=lambda o: o.status == 200 and len(_names(o.data)) >= (p["expect_min"] or 1))
    else:
        out = must(ctx, ctx.call("prontoui.searchSimpleQueryString", path=path, query=query, expect=tuple(p["expect_status"])),
                   "gateway search")
    if out is None or out.dry:
        return
    names = _names(out.data)
    ctx.output("status", out.status)
    ctx.output("hits", names[:50])
    if p["expect_min"] is not None:
        ctx.check("search:min_hits", len(names) >= p["expect_min"], f"{len(names)} hits, expected at least {p['expect_min']}")


TIMEOUT = Param("timeout_s", "number", "max seconds to wait until the objects are listed (backoff 1, 2, 4... s)", 60.0, minimum=0, maximum=900)

TOOLS = [
    ToolSpec("bff_version", "prontoui", "Read-only: the BFF version (application, version, 40-hex gitCommit); optionally the "
             "expected build (compare realms).",
             "read", (Param("expect_commit", "string", "expected gitCommit", None),),
             _version, operations=("prontoui.getVersion",), types=("functional", "smoke", "e2e")),
    ToolSpec("bff_analytics_config", "prontoui", "Read-only: the web analytics configuration (tracking flag, trackingIds).",
             "read", (Param("expect_tracking", "boolean", "expected tracking flag", None),),
             _analytics, operations=("prontoui.getAnalyticsConfiguration",), types=("functional", "smoke", "e2e")),
    ToolSpec("bff_menus", "prontoui", "Read-only: the UI menus; checks the expected menu ids (the Lookup page is 'lookups').",
             "read", (Param("expect_ids", "array", "menu ids that must be there", ["lookups"], items="string"),),
             _menus, operations=("prontoui.getMenus",), types=("functional", "smoke", "e2e")),
    ToolSpec("bff_resources", "prontoui", "Read-only: the UI text resources (count, no empty value, expected keys).",
             "read", (Param("min_keys", "integer", "minimum number of keys", 100, minimum=0),
                      Param("expect_keys", "array", "keys that must be there", ["LookupManagement.lookupsGrid.filterPlaceholder"],
                            items="string"),
                      Param("ignore_empty", "array", "keys whose empty value is a known finding (prontoui-resources-empty-key)",
                            ["Pillar.HeaderBar."], items="string")),
             _resources, operations=("prontoui.getResources",), types=("functional", "smoke", "e2e")),
    ToolSpec("bff_lookups", "prontoui", "Read-only: the gateway lookup table list; with expect_names (tables of this "
             "session) read until they are listed. Known 500 for Control Developers: use an EC account.",
             "read", (Param("expect_names", "array", "table names that must be listed", None, items="string"), TIMEOUT),
             _lookups, operations=("prontoui.getLookups",), types=("functional", "smoke", "e2e"),
             notes="verified-behavior lookup-list-500-control-developers"),
    ToolSpec("bff_search_nodes", "prontoui", "Read-only: gateway node search (q) through an indexed hierarchy; wait_s reads "
             "until expect_min hits (after indexing).",
             "read", (Param("dimension", "string", "hierarchy (or dimension) name"), Param("q", "string", "search term"),
                      Param("expect_min", "integer", "minimum hits", None, minimum=0),
                      Param("wait_s", "number", "read until expect_min hits, up to this many seconds (0: one read)", 0.0,
                            minimum=0, maximum=900),
                      Param("expect_status", "array", "accepted statuses for a single read", [200], items="integer")),
             _search, operations=("prontoui.searchSimpleQueryString",), types=("functional", "e2e")),
]
