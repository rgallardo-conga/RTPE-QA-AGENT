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
from . import dim_routes
from .common import must
from .core import Outcome, Param, ToolContext, ToolError, ToolSpec

COMMIT = re.compile(r"^[0-9a-f]{40}$")
SERVICE = Param("service", "string", "which service's endpoint: the Pronto UI BFF or uom (same route)", "prontoui",
                enum=("prontoui", "uom"))
BY = Param("by", "string", "address the object by its name or by its id (ids: the ledger's, or read once by the exact "
           "name)", "name", enum=("name", "id"))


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
    service = ctx.params["service"]
    out = _read(ctx, f"{service}.getVersion", "version", route="/version")
    if out is None or out.dry or not isinstance(out.data, dict):
        return
    data = out.data
    ctx.output("version", {k: data.get(k) for k in ("application", "version", "gitCommit")})
    ctx.check("version:application", bool(data.get("application")), f"application {data.get('application')!r}")
    if service == "prontoui":  # uom's /version answers only its application name (verified-behavior uom-version-application-only)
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
    service = ctx.params["service"]
    out = _read(ctx, f"{service}.getMenus", "menus", route="/menus")
    if out is None or out.dry:
        return
    items = (out.data or {}).get("items") if isinstance(out.data, dict) else None
    ids = [str(i.get("id")) for i in items or [] if isinstance(i, dict)]
    ctx.output("menu_ids", ids)
    ctx.check("menus:items", bool(ids), f"{len(ids)} menu items")
    expect = ctx.params["expect_ids"]
    for want in expect if expect is not None else (["lookups"] if service == "prontoui" else []):
        ctx.check(f"menus:{want}", want in ids, f"menu ids {ids}")


def _resources(ctx: ToolContext) -> None:
    service = ctx.params["service"]
    out = _read(ctx, f"{service}.getResources", "resources", route="/resources")
    if out is None or out.dry:
        return
    res = (out.data or {}).get("resources") if isinstance(out.data, dict) else None
    res = res if isinstance(res, dict) else {}
    ignored = set(ctx.params["ignore_empty"] or [])
    empty = [k for k, v in res.items() if (not isinstance(v, str) or not v.strip()) and k not in ignored]
    minimum = ctx.params["min_keys"] if ctx.params["min_keys"] is not None else (100 if service == "prontoui" else 1)
    ctx.output("count", len(res))
    ctx.output("bytes", out.size)
    ctx.check("resources:count", len(res) >= minimum, f"{len(res)} keys, expected at least {minimum}")
    ctx.check("resources:non_empty", not empty, f"{len(empty)} empty values: {', '.join(empty[:5])}" if empty else "every value is text")
    expect = ctx.params["expect_keys"]
    for key in expect if expect is not None else (PRONTOUI_KEYS if service == "prontoui" else []):
        ctx.check(f"resources:{key}", key in res, f"value {res.get(key)!r}")


PRONTOUI_KEYS = ["LookupManagement.lookupsGrid.filterPlaceholder"]


def _names(data: Any) -> list[str]:
    items = data if isinstance(data, list) else (data.get("data") or data.get("items") or []) if isinstance(data, dict) else []
    return [str(i.get("name")) for i in items if isinstance(i, dict) and i.get("name") is not None]


def _lookups(ctx: ToolContext) -> None:
    """The gateway table list; with expect_names (tables of this session), read until they are listed (e2e). With table:
    that table through the gateway (by name or id), and with nodes its records (columnSpec nameKey;D=node per key)."""
    p = ctx.params
    if p["table"]:
        _lookup_table(ctx)
        return
    if p["nodes"]:
        raise ToolError("bff_lookups: nodes need the table of the records.")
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


def _lookup_table(ctx: ToolContext) -> None:
    from .lookup import table_id

    p = ctx.params
    table = p["table"]
    if p["by"] == "id":
        path: dict[str, str] = {"table-id": table_id(ctx, table, owned=False)}
        key, record_key = "prontoui.getLookupById", "prontoui.getRecordByNameKeyWithId"
    else:
        path, key, record_key = {"table-name": table}, "prontoui.getLookupByName", "prontoui.getRecordByNameKey"
    out = ctx.poll("prontoui", key, path=path, timeout_s=p["timeout_s"], label="table") if p["wait"] else \
        must(ctx, ctx.call(key, path=path, expect=(200,), label="table"), "gateway table")
    if out is not None and not out.dry and isinstance(out.data, dict):
        ctx.output("table", {k: out.data.get(k) for k in ("id", "name")})
        if "name" in out.data:
            ctx.check("gateway:table", out.data.get("name") == table, f"name {out.data.get('name')!r}")
    if not p["nodes"]:
        return
    if not p["dimension"]:
        raise ToolError("bff_lookups: records need the dimension of their keys.")
    extra = "".join(f";{k['dimension']}={k['node']}" for k in p["extra_key"] or [])
    found = {}
    for node in [str(n) for n in p["nodes"]]:
        spec = f"nameKey;{p['dimension']}={node}{extra}"
        rec_path = {**path, "columnSpec": spec}
        got = ctx.poll("prontoui", record_key, path=rec_path, timeout_s=p["timeout_s"], label=f"record {node}") if p["wait"] \
            else must(ctx, ctx.call(record_key, path=rec_path, expect=(200,), label=f"record {node}"), f"gateway record {node}")
        if got is not None and not got.dry:
            found[node] = got.status
    if found:
        ctx.output("records", found)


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


GATEWAY_DIMENSION = {  # (dimension way, node way or None) -> operation
    ("name", None): "retrieveDimensionByName", ("id", None): "retrieveDimensionById",
    ("name", "name"): "retrieveDimensionByNameAndNodeByName", ("name", "id"): "retrieveDimensionByNameAndNodeById",
    ("id", "name"): "retrieveDimensionByIdAndNodeByName", ("id", "id"): "retrieveDimensionByIdAndNodeById",
}


def _bff_dimension(ctx: ToolContext) -> None:
    """A dimension (and optionally one node) through the gateway, each addressed by name or by id (`by`, `address`; ids
    from the ledger, or read once from the dimension service by the exact name); wait_s reads until the BFF sees it
    (e2e after a write)."""
    p = ctx.params
    how = dim_routes.ways(ctx)
    dim_way, node_way = how["dimension"], (how["node"] if p["node"] else None)
    path: dict[str, str] = {}
    if dim_way == "id":
        path["dimensionId"] = dim_routes.object_id(ctx, dim_routes.Obj(p["dimension"]), 0, owned=False)
    else:
        path["dimensionName"] = p["dimension"]
    if node_way == "id":
        path["nodeId"] = dim_routes.object_id(ctx, dim_routes.Obj(p["dimension"], None, p["node"]), 1, owned=False)
    elif node_way == "name":
        path["nodeName"] = p["node"]
    key = f"prontoui.{GATEWAY_DIMENSION[(dim_way, node_way)]}"
    if p["wait_s"]:
        out = ctx.poll("prontoui", key, path=path, timeout_s=p["wait_s"], label="visible")
    else:
        out = must(ctx, ctx.call(key, path=path, expect=tuple(p["expect_status"])), "gateway dimension")
    if out is None or out.dry:
        return
    ctx.output("status", out.status)
    if isinstance(out.data, dict):
        ctx.output("name", out.data.get("name"))
        if out.status == 200 and "name" in out.data:
            want = p["node"] or p["dimension"]
            ctx.check("gateway:node" if p["node"] else "gateway:dimension", out.data.get("name") == want,
                      f"name {out.data.get('name')!r}")


def _bff_evaluate_debug(ctx: ToolContext) -> None:
    """Debug evaluation through the gateway (the UI's call), the method by its name or id: one item per node key;
    optional expected values of the last element."""
    from .evaluation import method_id

    p = ctx.params
    nodes = [str(n) for n in p["nodes"]]
    body = {"shared": {"key": [], "elements": [], "overrides": [], "scales": [], "itemContext": {}},
            "batchItems": [{"key": [{"dimName": p["dimension"], "nodeName": n}]} for n in nodes]}
    if p["by"] == "id":
        key, path = "prontoui.methodEvaluateByIdDebug", {"method-id": method_id(ctx, p["method"], owned=False)}
    else:
        key, path = "prontoui.methodEvaluateByNameDebug", {"method-name": p["method"]}
    if p["expected"]:
        want = [str(v) for v in p["expected"]]
        out = ctx.poll("prontoui", key, path=path, body=body, timeout_s=p["timeout_s"],
                       label="values", until=lambda o: o.status == 200 and [str(v) for v in _last_values(o.data)] == want)
    else:
        out = must(ctx, ctx.call(key, path=path, body=body, expect=(200,)), "gateway evaluate")
    if out is None or out.dry:
        return
    ctx.output("values", dict(zip(nodes, _last_values(out.data))))


def _last_values(data: Any) -> list[Any]:
    """The value of the last element per item: itemResults[].elements[] (values endpoints) or
    evaluations[].results.elements[] (the gateway debug evaluation)."""
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("itemResults"), list):
        groups = [i.get("elements") if isinstance(i, dict) else None for i in data["itemResults"]]
    else:
        groups = [((e.get("results") or {}).get("elements") if isinstance(e, dict) else None) for e in data.get("evaluations") or []]
    return [g[-1].get("value") if g and isinstance(g[-1], dict) else None for g in groups]


USER_DATA = {"prontoui": ("prontoui.saveUserData", "prontoui.getUserData", "prontoui.deleteUserData", "user_data_prontoui"),
             "uom": ("uom.saveUserData", "uom.getUserData", "uom.deleteUserData", "user_data_uom")}


def _save_user_data(ctx: ToolContext) -> None:
    p = ctx.params
    save, read, _, kind = USER_DATA[p["service"]]
    name = p["name"]
    ctx.claim(name)
    out = must(ctx, ctx.call(save, path={"name": name}, body={"owner": ctx.tag, "value": str(p["value"])}, expect=(200, 201, 204)),
               "save user data")
    ctx.created(kind, name, out, cleanup=("delete_user_data", {"service": p["service"], "name": name}))
    ctx.poll(p["service"], read, path={"name": name}, timeout_s=p["timeout_s"], label="saved",
             until=lambda o: o.status == 200 and str((o.data or {}).get("value")) == str(p["value"]))
    ctx.output("name", name)


def _delete_user_data(ctx: ToolContext) -> None:
    p = ctx.params
    _, read, delete, kind = USER_DATA[p["service"]]
    ctx.require(kind, p["name"], delete=True)
    out = must(ctx, ctx.call(delete, path={"name": p["name"]}, expect=(200, 202, 204), once=True), "delete user data")
    gone = ctx.poll(p["service"], read, path={"name": p["name"]}, until=lambda o: o.status in (204, 404),
                    timeout_s=p["timeout_s"], label="gone", soft=True)
    ctx.deleted(kind, p["name"], out, gone=None if not ctx.live else bool(gone and gone.ok))


TOOLS_MORE = [
    ToolSpec("bff_dimension", "prontoui", "Read a dimension (and one node) through the gateway, each by name or by id; wait_s "
             "reads until the BFF sees it.",
             "read", (Param("dimension", "string", "dimension name"), Param("node", "string", "node name", None),
                      dim_routes.BY, dim_routes.ADDRESS,
                      Param("wait_s", "number", "read until 200, up to this many seconds (0: one read)", 0.0, minimum=0, maximum=900),
                      Param("expect_status", "array", "accepted statuses for a single read", [200], items="integer")),
             _bff_dimension, operations=tuple(f"prontoui.{op}" for op in GATEWAY_DIMENSION.values()),
             types=("functional", "smoke", "e2e")),
    ToolSpec("bff_evaluate_debug", "prontoui", "Debug evaluation of a pricing method (by its name or id) through the gateway "
             "(the UI's call); with expected values it reads until they appear.",
             "read", (Param("method", "string", "pricing method name"), Param("dimension", "string", "dimension of the keys"),
                      Param("nodes", "array", "node names (one item each)", items="string"), BY,
                      Param("expected", "array", "expected value of the last element per item", None, items="any"), TIMEOUT),
             _bff_evaluate_debug, operations=("prontoui.methodEvaluateByNameDebug", "prontoui.methodEvaluateByIdDebug"),
             types=("functional", "e2e")),
    ToolSpec("save_user_data", "prontoui", "Save a per-user entry (run tag) in prontoui or uom and read it back; its delete "
             "is the cleanup.",
             "write-own", (Param("service", "string", "service", "prontoui", enum=tuple(USER_DATA)),
                           Param("name", "string", "entry name (must carry the run tag)", "${tag}_UD"),
                           Param("value", "string", "value", "1"), TIMEOUT),
             _save_user_data, produces=("user_data",), cleanup="delete_user_data",
             operations=("prontoui.saveUserData", "prontoui.getUserData", "uom.saveUserData", "uom.getUserData"),
             types=("e2e", "functional")),
    ToolSpec("delete_user_data", "prontoui", "Delete a per-user entry this session saved (sent once).",
             "write-own", (Param("service", "string", "service", "prontoui", enum=tuple(USER_DATA)),
                           Param("name", "string", "entry name (ledger)"), TIMEOUT),
             _delete_user_data, requires=("user_data",),
             operations=("prontoui.deleteUserData", "prontoui.getUserData", "uom.deleteUserData", "uom.getUserData"),
             types=("e2e", "functional")),
]

TOOLS = [
    ToolSpec("bff_version", "prontoui", "Read-only: the version of the BFF (application, version, 40-hex gitCommit) or of "
             "uom (service); optionally the expected build (compare realms).",
             "read", (Param("expect_commit", "string", "expected gitCommit", None), SERVICE),
             _version, operations=("prontoui.getVersion", "uom.getVersion"), types=("functional", "smoke", "e2e")),
    ToolSpec("bff_analytics_config", "prontoui", "Read-only: the web analytics configuration (tracking flag, trackingIds).",
             "read", (Param("expect_tracking", "boolean", "expected tracking flag", None),),
             _analytics, operations=("prontoui.getAnalyticsConfiguration",), types=("functional", "smoke", "e2e")),
    ToolSpec("bff_menus", "prontoui", "Read-only: the UI menus of the BFF or of uom (service); checks the expected menu ids "
             "(default for the BFF: the Lookup page, 'lookups').",
             "read", (Param("expect_ids", "array", "menu ids that must be there (default: lookups for prontoui, none for uom)",
                            None, items="string"), SERVICE),
             _menus, operations=("prontoui.getMenus", "uom.getMenus"), types=("functional", "smoke", "e2e")),
    ToolSpec("bff_resources", "prontoui", "Read-only: the UI text resources of the BFF or of uom (service): count, no empty "
             "value, expected keys.",
             "read", (Param("min_keys", "integer", "minimum number of keys (default: 100 for prontoui, 1 for uom)", None,
                            minimum=0),
                      Param("expect_keys", "array", "keys that must be there (default: the Lookup page's filter placeholder "
                            "for prontoui, none for uom)", None, items="string"),
                      Param("ignore_empty", "array", "keys whose empty value is a known finding (prontoui-resources-empty-key)",
                            ["Pillar.HeaderBar."], items="string"), SERVICE),
             _resources, operations=("prontoui.getResources", "uom.getResources"), types=("functional", "smoke", "e2e")),
    ToolSpec("bff_lookups", "prontoui", "Read-only: the gateway lookup table list (expect_names: read until this session's "
             "tables are listed; known 500 for Control Developers), or one table by name or id (table) and its records "
             "(nodes: columnSpec nameKey;D=node).",
             "read", (Param("expect_names", "array", "table names that must be listed", None, items="string"),
                      Param("table", "string", "read this table through the gateway instead of the list", None), BY,
                      Param("dimension", "string", "dimension of the record keys", None),
                      Param("nodes", "array", "record keys to read (one read per node)", None, items="string"),
                      Param("extra_key", "array", "fixed key parts [{dimension, node}]", None, items="object"),
                      Param("wait", "boolean", "read until 200 (after a write) instead of one read", False), TIMEOUT),
             _lookups, operations=("prontoui.getLookups", "prontoui.getLookupByName", "prontoui.getLookupById",
                                   "prontoui.getRecordByNameKey", "prontoui.getRecordByNameKeyWithId"),
             types=("functional", "smoke", "e2e"), notes="verified-behavior lookup-list-500-control-developers"),
    ToolSpec("bff_search_nodes", "prontoui", "Read-only: gateway node search (q) through an indexed hierarchy; wait_s reads "
             "until expect_min hits (after indexing).",
             "read", (Param("dimension", "string", "hierarchy (or dimension) name"), Param("q", "string", "search term"),
                      Param("expect_min", "integer", "minimum hits", None, minimum=0),
                      Param("wait_s", "number", "read until expect_min hits, up to this many seconds (0: one read)", 0.0,
                            minimum=0, maximum=900),
                      Param("expect_status", "array", "accepted statuses for a single read", [200], items="integer")),
             _search, operations=("prontoui.searchSimpleQueryString",), types=("functional", "e2e")),
]

TOOLS += TOOLS_MORE
