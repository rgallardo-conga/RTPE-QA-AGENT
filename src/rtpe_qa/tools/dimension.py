"""Dimension tools: one dimension with its levels, n nodes per level, hierarchies, reads, searches and deletes.

Payloads are the ones the lifecycle recipes verified live in qa2 (catalog/lifecycles.yaml fixtures). Reads after a
write use pros-dimension-consistency: HIGHEST; a dimension write reaches the other services later, so creates poll
until consistent and record time_to_consistency_ms.
"""

from __future__ import annotations

from .common import HIGHEST, LOCALE, chunks, labels, must, names_from
from .core import Param, ToolContext, ToolError, ToolFailure, ToolSpec
from .dim_routes import ADDRESS, BY, WAYS, Obj, by_names, ids_of, object_id, resolve, variants, ways

DIM = Param("dimension", "string", "name of a dimension this session created (ledger)")
D, DL, DLN, DN = ("dimension",), ("dimension", "level"), ("dimension", "level", "node"), ("dimension", "node")
DLNA, DNA, DDEF = ("dimension", "level", "node", "attribute"), ("dimension", "node", "attribute"), ("dimension", "definition")
OPTIONAL_LEVEL = "level (aspect) name; without it the dimension-level node routes are used"


def own_child(ctx: ToolContext, kind: str, name: str, dim: str, *, delete: bool = False) -> dict:
    """The ledger record of a level or attribute definition this session created in `dim` (renames followed). Their
    names are unique only within the dimension. delete=True: refused when its delete was already sent."""
    ctx.require("dimension", dim)
    ledger = ctx.session.ledger()
    target = ctx.client.target
    found = next((r for r in reversed(ledger.creates()) if r.get("kind") == kind and r.get("name") == name
                  and (r.get("parent") or {}).get("name") == dim and ledger._same_owner(r, target)), None)
    if found is None:
        raise ToolError(f"{ctx.spec.name}: {kind} {name!r} of {dim} is not in the ledger of session {ctx.tag} (only objects "
                        "this session created can be changed or deleted).")
    if delete and any(r.get("kind") == kind and r.get("name") == name
                      and ledger.current("dimension", (r.get("parent") or {}).get("name") or "") == dim
                      for r in ledger.deletes()):
        raise ToolError(f"{ctx.spec.name}: a delete of {kind} {name!r} of {dim} was already sent in session {ctx.tag}: it is "
                        "never sent again (user decisions 2026-11-27).")
    return found


def _create_dimension(ctx: ToolContext) -> None:
    p = ctx.params
    name, locale = p["name"], p["locale"]
    body = {"name": name, "defaultLocale": locale, "labels": labels(name, locale)}
    if p["locales"]:  # labels in a locale the dimension does not declare are dropped (qa2 2026-11-30)
        body["locales"] = list(dict.fromkeys([locale, *p["locales"]]))
    out = must(ctx, ctx.call("dimension.createDimension", body=body, expect=(201,)), "create dimension")
    dim_id = ctx.capture(out, "id", "dim_id", required=False)
    ctx.created("dimension", name, out, id=dim_id, cleanup=("delete_dimension", {"name": name}),
                delete={"call": "dimension.deleteDimension_1", "path": {"dimName": name}})
    levels: dict[str, str] = {}
    for level in p["levels"]:
        # 404 DIM-001101 for a dimension created a moment ago (qa2 2026-11-28): nothing was created, sent again
        key, path = resolve(ctx, "POST", Obj(name), "/aspects")
        lo = must(ctx, ctx.call(key, path=path, body={"name": level, "labels": labels(level, locale)},
                                expect=(201,), retry_on=(404,), attempts=5, delay_s=2, label=f"create_level:{level}"), f"create level {level}")
        levels[level] = ctx.capture(lo, "id", f"level_{level}_id", required=False)
        ctx.created("level", level, lo, id=levels[level], parent={"kind": "dimension", "name": name})
    ctx.output("name", name)
    ctx.output("id", dim_id)
    ctx.output("levels", levels)

    def complete(o) -> bool:
        aspects = {a.get("name") for a in (o.data or {}).get("aspects") or [] if isinstance(a, dict)} if isinstance(o.data, dict) else set()
        return o.status == 200 and set(p["levels"]) <= aspects

    ctx.poll("dimension", "dimension.getDimensionMetadata_1", path={"dimName": name}, headers=HIGHEST, until=complete,
             timeout_s=p["timeout_s"])
    for consumer in p["wait_for"]:
        if consumer == "prontoui":
            ctx.poll("prontoui", "prontoui.retrieveDimensionByName", path={"dimensionName": name}, timeout_s=p["timeout_s"], soft=True)
        else:
            raise ToolError(f"create_dimension: wait_for {consumer!r} is not a consumer read (known: prontoui).")


NEEDS_LEVEL = "dimension-node-create-needs-level"


def _add_nodes(ctx: ToolContext) -> None:
    p = ctx.params
    dim, level = p["dimension"], p["level"]
    ctx.require("dimension", dim)
    if p["dimension_route"]:
        if level:
            raise ToolError("add_nodes: dimension_route probes the create routes without a level: drop level.")
    elif not level:
        raise ToolError("add_nodes: give level (nodes are created on a level's route; dimension_route probes the routes "
                        "without one, which answer 400 DIM-001207).")
    names = names_from(ctx, p["names"], p["count"], p["prefix"], p["start"])
    parents = p["parents"] or []
    if parents and not p["parent_level"]:
        raise ToolError("add_nodes: parents need parent_level (the upper level, created first).")
    nodes = []
    for i, name in enumerate(names):
        ancestors = [{"aspectName": p["parent_level"], "nodeName": str(parents[i % len(parents)])}] if parents else []
        nodes.append({"name": name, "labels": labels(name, p["locale"]), "ancestors": ancestors})
    if p["dimension_route"]:
        _probe_dimension_route(ctx, dim, nodes)
        return
    parent = {"kind": "dimension", "name": dim, "level": level}
    if p["single"]:  # one POST per node: the single-node route answers the created node (with its id)
        if len(nodes) > 100:
            raise ToolError("add_nodes: single sends one request per node; use it for at most 100 nodes (batch otherwise).")
        key, path = resolve(ctx, "POST", Obj(dim, level), "/nodes")
        for node in nodes:
            out = must(ctx, ctx.call(key, path=path, body=node, expect=(201,), retry_on=(404,), attempts=5, delay_s=2,
                                     label=f"node {node['name']}"), f"add node {node['name']}")
            node_id = ctx.capture(out, "id", f"node_{node['name']}_id", required=False)
            ctx.created("nodes", f"{dim}/{level}/{node['name']}", out, names=[node["name"]], parent=parent)
            if ctx.live and node_id:  # the by-id routes of this node use it (rtpe_qa.tools.dim_routes)
                ctx.session.append({"type": "id", "kind": "node", "name": node["name"], "dimension": dim, "level": level,
                                    "id": node_id, "owned": True, "tool": ctx.spec.name, "invocation": ctx.invocation,
                                    "planned": False})
    else:
        key, path = resolve(ctx, "POST", Obj(dim, level), "/nodes/batch")
        for n, batch in enumerate(chunks(nodes, p["batch_size"]), start=1):
            out = must(ctx, ctx.call(key, path=path, body={"nodes": batch}, expect=(200,), retry_on=(404,), attempts=5,
                                     delay_s=2, label=f"nodes_batch_{n}"), f"add nodes batch {n}")
            ctx.created("nodes", f"{dim}/{level}/batch{n}", out, names=[x["name"] for x in batch], parent=parent)
    ctx.output("dimension", dim)
    ctx.output("level", level)
    ctx.output("nodes", names if len(names) <= 50 else names[:25] + ["..."] + names[-5:])
    ctx.output("count", len(names))
    for node in dict.fromkeys([names[0], names[-1]]):
        ctx.poll("dimension", "dimension.getNodeMetadata_9", path={"dimName": dim, "aspectName": level, "nodeName": node},
                 headers=HIGHEST, timeout_s=p["timeout_s"], label=f"node {node}")


def _probe_dimension_route(ctx: ToolContext, dim: str, nodes: list[dict]) -> None:
    """The dimension-level create routes (no level in the URI): one request, the single-node route with single, else the
    batch. Documented answer: 400 DIM-001207, nothing created (verified-behavior dimension-node-create-needs-level). A 2xx
    would be a finding: its nodes are recorded (the dimension's delete removes them) and the check fails."""
    p = ctx.params
    if p["single"]:
        key, path = resolve(ctx, "POST", Obj(dim), "/nodes")
        body: dict = nodes[0]
        sent = nodes[:1]
    else:
        key, path = resolve(ctx, "POST", Obj(dim), "/nodes/batch")
        body, sent = {"nodes": nodes}, nodes
    out = ctx.call(key, path=path, body=body, expect=(400,), label="create without level")
    ctx.output("dimension", dim)
    ctx.output("route", key)
    if out.dry:
        return
    if isinstance(out.status, int) and 200 <= out.status < 300:
        ctx.created("nodes", f"{dim}/-/probe", out, names=[n["name"] for n in sent], parent={"kind": "dimension", "name": dim})
    ok = out.status == 400 and out.error_id == "DIM-001207"
    ctx.check(f"documented:{NEEDS_LEVEL}", ok, f"{out.status} {out.error_id} (documented: 400 DIM-001207, nothing created)")
    if ok:
        ctx.output("known", NEEDS_LEVEL)


def _create_hierarchy(ctx: ToolContext) -> None:
    p = ctx.params
    dim, name = p["dimension"], p["name"]
    ctx.require("dimension", dim)
    body = {"name": name, "defaultLocale": p["locale"], "locales": [p["locale"]], "labels": labels(name, p["locale"]),
            "levels": [{"name": level} for level in p["levels"]]}
    key, path = resolve(ctx, "POST", Obj(dim), "/hierarchies")
    out = must(ctx, ctx.call(key, path=path, body=body, expect=(201,), retry_on=(404,), attempts=5, delay_s=2), "create hierarchy")
    hid = ctx.capture(out, "id", "hierarchy_id", required=False)
    ctx.created("hierarchy", name, out, id=hid, parent={"kind": "dimension", "name": dim},
                cleanup=("delete_hierarchy", {"dimension": dim, "name": name}),
                delete={"call": "dimension.deleteHierarchyByName", "path": {"dimName": dim, "hierarchyName": name}})
    ctx.output("name", name)
    ctx.output("id", hid)
    ctx.poll("dimension", "dimension.accessDefaultHierarchy_1", path={"dimName": name}, headers=HIGHEST, timeout_s=p["timeout_s"])


def _update_hierarchy_levels(ctx: ToolContext) -> None:
    """New levels and label of a hierarchy this session created. The hierarchy is addressed as a dimension (its own name
    or id: PUT /dimensions/(name|id)/{hierarchy}/hierarchies/levels, as lifecycle dimension-structure verified); read
    its levels until they show."""
    p = ctx.params
    name = p["name"]
    rec = ctx.require("hierarchy", name)
    body = {"defaultLocale": p["locale"], "locales": [p["locale"]], "labels": labels(p["label"] or f"{name} updated", p["locale"]),
            "levels": [{"name": level} for level in p["levels"]]}
    if p["by"] == "id":
        if not rec.get("id"):
            raise ToolError(f"update_hierarchy_levels: the ledger has no id for {name} (its create answered without one).")
        key, path = "dimension.updateHierarchyLevels", {"dimID": str(rec["id"])}
    else:
        key, path = "dimension.updateHierarchyLevels_1", {"dimName": name}
    must(ctx, ctx.call(key, path=path, body=body, expect=(200,), retry_on=(404,), attempts=5, delay_s=2),
         "update hierarchy levels")
    want = set(p["levels"])
    ctx.poll("dimension", "dimension.listAspects_1", path={"dimName": name}, headers=HIGHEST, timeout_s=p["timeout_s"],
             label="levels", until=lambda o: o.status == 200 and want <= set(ids_of(o.data)))
    ctx.output("hierarchy", name)
    ctx.output("levels", p["levels"])


def _delete_hierarchy(ctx: ToolContext) -> None:
    p = ctx.params
    dim, name = p["dimension"], p["name"]
    ctx.require("hierarchy", name, delete=True)
    out = must(ctx, ctx.call("dimension.deleteHierarchyByName", path={"dimName": dim, "hierarchyName": name},
                             expect=(204,), once=True), "delete hierarchy")
    gone = ctx.poll("dimension", "dimension.accessDefaultHierarchy_1", path={"dimName": name}, headers=HIGHEST,
                    until=lambda o: o.status == 404, timeout_s=p["timeout_s"], label="gone", soft=True)
    ctx.deleted("hierarchy", name, out, gone=None if gone is None and not ctx.live else bool(gone and gone.ok),
                parent={"kind": "dimension", "name": dim})


def _read_dimension(ctx: ToolContext) -> None:
    """Read a dimension and, on request, a level, a node (level route, or the dimension-level route without a level), an
    attribute definition or a node's attribute value, lists (levels, attribute definitions, a node's attribute values,
    hierarchies) and a batch of nodes by names or by ids. Any dimension (reads change nothing); every object by name or
    by id (`by`, `address`): its id is read by name first when the session does not hold it."""
    p = ctx.params
    headers = {"pros-dimension-consistency": p["consistency"]} if p["consistency"] else None
    dim, level, node, attr = p["name"], p["level"], p["node"], p["attribute"]
    key, path = resolve(ctx, "GET", Obj(dim), owned=False)
    out = must(ctx, ctx.call(key, path=path, headers=headers, expect=tuple(p["expect_status"])), "read dimension")
    if not out.dry:
        if not (isinstance(out.status, int) and 200 <= out.status < 300) or not isinstance(out.data, dict):
            return
        ctx.output("id", out.data.get("id"))
        ctx.output("levels", [a.get("name") for a in out.data.get("aspects") or [] if isinstance(a, dict)])

    def read(method: str, obj: Obj, suffix: str, what: str, body=None, none: tuple[int, str] | None = None) -> None:
        """none: (status, error id) of the documented answer when the object does not exist (output None)."""
        k, pa = resolve(ctx, method, obj, suffix, owned=False)
        res = ctx.call(k, path=pa, headers=headers, body=body, expect=(200, none[0]) if none else (200,), label=what)
        if none and not res.dry and res.status == none[0]:
            if res.error_id != none[1]:
                raise ToolFailure(f"read {what}: {res.key} answered {res.status} (error id {res.error_id}), not {none[1]}")
            ctx.output(f"{what}_id", None)
            ctx.note(f"{what}: none configured ({res.status} {res.error_id}, the documented answer)")
            return
        must(ctx, res, f"read {what}")
        if res.dry:
            return
        data = res.data
        if isinstance(data, dict) and "id" in data:
            ctx.output(f"{what}_id", data.get("id"))
        items = data if isinstance(data, list) else None
        if items is not None:
            ctx.output(what, [i.get("name") if isinstance(i, dict) and "name" in i else i for i in items][:50])

    if level is not None and node is None and attr is None:
        read("GET", Obj(dim, level), "", "level")
    if node is not None:
        read("GET", Obj(dim, level, node), "", "node")
    if attr is not None:
        read("GET", Obj(dim, level if node is not None else None, node, attr), "", "attribute" if node is None else "value")
    for what in p["list"] or []:
        if what == "levels":
            read("GET", Obj(dim), "/aspects", "level_list")
        elif what == "attributes":
            read("GET", Obj(dim), "/node-attributes", "attribute_list")
        elif what == "hierarchies":  # GET .../hierarchies is the default hierarchy: 404 DIM-010006 while none is configured
            read("GET", Obj(dim), "/hierarchies", "default_hierarchy", none=(404, "DIM-010006"))
        elif what == "values":
            if node is None:
                raise ToolError("read_dimension: list values needs node.")
            read("GET", Obj(dim, level, node), "/attributes", "value_list")
        elif what == "index":  # GET /index: the tenant's search index (the spec documents 404 when there is none)
            res = must(ctx, ctx.call("dimension.getIndex", headers=headers, expect=(200, 404), label="index"), "read index")
            if not res.dry:
                ctx.output("index", {"status": res.status, "keys": sorted(res.data)[:20] if isinstance(res.data, dict) else None,
                                     "error_id": res.error_id if res.status == 404 else None})
        else:
            raise ToolError(f"read_dimension: unknown list {what!r} (levels, attributes, values, hierarchies, index).")
    if p["nodes"]:
        names = [str(n) for n in p["nodes"]]
        if ways(ctx)["node"] == "id":
            depth = 2 if level is not None else 1
            ids = [object_id(ctx, Obj(dim, level, n), depth, owned=False) for n in names]
            read("POST", Obj(dim, level), "/nodes/id", "node_batch", body={"id": ids})
        else:
            read("POST", Obj(dim, level), "/nodes/name", "node_batch", body={"name": names})
    if p["resolve"]:
        _batch_resolve(ctx, headers)


def _batch_resolve(ctx: ToolContext, headers: dict | None) -> None:
    """POST /dimensions/resolve: nodes of any dimensions in one request, each item {dimension, node} addressed as the
    tool's `by`/`address` say, or as the item's own address ({dimension: name|id, node: name|id}); ids are read once by
    the exact names."""
    items, shown = [], []
    for item in ctx.params["resolve"]:
        if not isinstance(item, dict) or not item.get("dimension") or not item.get("node"):
            raise ToolError(f"read_dimension: each resolve item needs dimension and node, got {item!r}.")
        own = item.get("address") or {}
        bad = {k: v for k, v in own.items() if k not in ("dimension", "node") or v not in WAYS} if isinstance(own, dict) else own
        if bad:
            raise ToolError(f"read_dimension: resolve address {bad!r} is invalid: keys dimension and node, values name or id.")
        how = {**ways(ctx), **own}
        dim, node = str(item["dimension"]), str(item["node"])
        entry = {"dimID": object_id(ctx, Obj(dim), 0, owned=False)} if how["dimension"] == "id" else {"dimName": dim}
        if how["node"] == "id":
            entry["nodeID"] = object_id(ctx, Obj(dim, None, node), 1, owned=False)
        else:
            entry["nodeName"] = node
        items.append(entry)
        shown.append(f"{dim}/{node}")
    out = must(ctx, ctx.call("dimension.batchResolve", headers=headers, body={"nodes": items}, expect=(200,), label="resolve"),
               "batch resolve")
    if out.dry:
        return
    got = (out.data or {}).get("nodes") if isinstance(out.data, dict) else None
    got = got if isinstance(got, list) else []
    resolved = {}
    for key, res in zip(shown, got):
        name = ((res.get("node") or {}).get("name")) if isinstance(res, dict) else None
        resolved[key] = name
        ctx.check(f"resolve:{key}", name == key.rsplit("/", 1)[1], f"resolved {name!r}")
    ctx.output("resolved", resolved)
    if len(got) != len(shown):
        ctx.check("resolve:count", False, f"{len(got)} answers for {len(shown)} items")


def _search_nodes(ctx: ToolContext) -> None:
    p = ctx.params
    obj = Obj(p["dimension"], p["level"])
    if p["simple"]:  # GET .../nodes?q=: the simple query-string search
        key, path = resolve(ctx, "GET", obj, "/nodes", owned=False)
        body, query = None, {"q": p["query"]}
    else:
        key, path = resolve(ctx, "POST", obj, "/nodes/search", owned=False)
        body, query = {"query": {"query": p["query"]}, "options": {"pageSize": p["page_size"], "pageNumber": 1}}, None

    def hits(o) -> list:
        data = o.data or {}
        items = data.get("nodes") or data.get("content") or data.get("results") or data.get("data") or (data if isinstance(data, list) else [])
        return items if isinstance(items, list) else []

    if p["wait_s"]:  # right after indexing the search answers 0 hits for a while (qa2 2026-11-28)
        out = ctx.poll("dimension", key, path=path, query=query, body=body, headers=HIGHEST, timeout_s=p["wait_s"],
                       label="search hits", until=lambda o: o.status == 200 and len(hits(o)) >= (p["expect_min"] or 1))
    else:
        out = must(ctx, ctx.call(key, path=path, query=query, body=body, headers=HIGHEST, expect=(200,)), "search nodes")
    if out is not None and not out.dry:
        n = len(hits(out))
        ctx.output("hits", n)
        if p["expect_min"] is not None:
            ctx.check("search:min_hits", n >= p["expect_min"], f"{n} hits, expected at least {p['expect_min']}")


def _delete_dimension(ctx: ToolContext) -> None:
    name = ctx.params["name"]
    ctx.require("dimension", name, delete=True)
    # 409 DIM-001010 'modified by another operation' right after other writes (qa2 2026-11-28): a rejected delete changed
    # nothing, so it is sent again; any other answer (a 5xx included) is final
    key, path = resolve(ctx, "DELETE", Obj(name))
    out = must(ctx, ctx.call(key, path=path, expect=(204,), retry_on=(409,), attempts=4, delay_s=5), "delete dimension")
    gone = ctx.poll("dimension", "dimension.getDimensionMetadata_1", path={"dimName": name}, headers=HIGHEST,
                    until=lambda o: o.status == 404, timeout_s=ctx.params["timeout_s"], label="gone", soft=True)
    ctx.deleted("dimension", name, out, gone=None if not ctx.live else bool(gone and gone.ok))
    if ctx.live and not (gone and gone.ok):
        ctx.note("a deleted dimension may answer 200 at HIGHEST for minutes (verified-behavior "
                 "dimension-hierarchy-outlives-dimension); the leftover check at session close reads it again")


TIMEOUT = Param("timeout_s", "number", "max seconds to wait until the change is visible (backoff 1, 2, 4... s)", 60.0, minimum=0, maximum=900)


def _own_nodes(ctx: ToolContext, dim: str, names: list[str]) -> None:
    """Nodes this session added to `dim`, under their current names (renames by this session are followed)."""
    ctx.require("dimension", dim)
    ledger = ctx.session.ledger()
    mine = {n for r in ledger.creates() if r.get("kind") == "nodes" and (r.get("parent") or {}).get("name") == dim
            for n in r.get("names") or []}
    for r in ledger.records:
        if r.get("type") == "rename" and r.get("kind") == "node" \
                and ledger.current("dimension", (r.get("parent") or {}).get("name") or "") == dim \
                and (r.get("planned") is True) == (not ledger.live) and r.get("name") in mine:
            mine = (mine - {r["name"]}) | {r["new"]}
    missing = [n for n in names if n not in mine]
    if missing:
        raise ToolError(f"{ctx.spec.name}: {', '.join(missing)} are not nodes this session added to {dim}.")


def _rename_nodes(ctx: ToolContext) -> None:
    p = ctx.params
    dim, level, renames = p["dimension"], p["level"], {str(k): str(v) for k, v in (p["renames"] or {}).items()}
    if not renames:
        raise ToolError("rename_nodes: renames {old: new} is empty.")
    _own_nodes(ctx, dim, list(renames))
    for old, new in renames.items():
        # the old name may stay reserved for a few seconds after a rename (verified-behavior dimension-rename-old-name-reserved)
        key, path = resolve(ctx, "PUT", Obj(dim, level, old), "/name")
        must(ctx, ctx.call(key, path=path, body=new, expect=(204,), retry_on=(409,), attempts=5, delay_s=3,
                           label=f"rename:{old}->{new}"), f"rename {old}")
        ctx.session.append({"type": "rename", "kind": "node", "name": old, "new": new, "parent": {"kind": "dimension", "name": dim},
                            "tool": ctx.spec.name, "invocation": ctx.invocation, "planned": not ctx.live})
        read, read_path = by_names("GET", Obj(dim, level, new))
        ctx.poll("dimension", read, path=read_path, headers=HIGHEST, timeout_s=p["timeout_s"], label=f"renamed {new}")
    ctx.output("renamed", renames)


def _delete_nodes(ctx: ToolContext) -> None:
    p = ctx.params
    dim, level, names = p["dimension"], p["level"], [str(n) for n in p["names"]]
    _own_nodes(ctx, dim, names)
    for name in names:
        key, path = resolve(ctx, "DELETE", Obj(dim, level, name))
        out = ctx.call(key, path=path, expect=(204,), once=True, label=f"delete:{name}")
        if not out.dry:
            ctx.check(f"delete:{name}", out.ok, f"DELETE answered {out.status}")
        read, read_path = by_names("GET", Obj(dim, level, name))
        gone = ctx.poll("dimension", read, path=read_path, headers=HIGHEST, until=lambda o: o.status == 404,
                        timeout_s=p["timeout_s"], label=f"gone {name}", soft=True)
        ctx.deleted("node", name, out, gone=None if not ctx.live else bool(out.ok and gone and gone.ok),
                    parent={"kind": "dimension", "name": dim})


def _set_attributes(ctx: ToolContext) -> None:
    """Define an integer attribute on a dimension of this session and set it on nodes (typed JSON value: verified-behavior
    dimension-attribute-value-media), then read each value back on the same route. Attributes go with the dimension."""
    p = ctx.params
    dim, level, attr = p["dimension"], p["level"], p["attribute"]
    values = {str(k): int(v) for k, v in (p["values"] or {}).items()}
    _own_nodes(ctx, dim, list(values))
    if p["define"]:
        key, path = resolve(ctx, "POST", Obj(dim), "/node-attributes")
        out = must(ctx, ctx.call(key, path=path, body={"name": attr, "labels": labels(attr, p["locale"]),
                                                       "constraints": {"type": "integer-constraints", "min": 0}},
                                 expect=(201,), retry_on=(404,), attempts=5, delay_s=2), "define attribute")
        attr_id = ctx.capture(out, "id", "attribute_id", required=False)
        ctx.created("attribute", attr, out, id=attr_id, parent={"kind": "dimension", "name": dim})
        read, read_path = by_names("GET", Obj(dim, attribute=attr))
        ctx.poll("dimension", read, path=read_path, headers=HIGHEST, timeout_s=p["timeout_s"], label=f"attribute {attr}")
    else:
        own_child(ctx, "attribute", attr, dim)
    for node, value in values.items():
        obj = Obj(dim, level, node, attr)
        key, path = resolve(ctx, "PUT", obj)
        out = must(ctx, ctx.call(key, path=path, body={"type": "integer", "integer": str(value)}, expect=(204,),
                                 label=f"value:{node}"), f"set {attr} on {node}")
        ctx.created("attribute_value", f"{node}#{attr}", out, parent={"kind": "dimension", "name": dim})
        read, read_path = resolve(ctx, "GET", obj)
        ctx.poll("dimension", read, path=read_path, headers=HIGHEST, timeout_s=p["timeout_s"], label=f"value {node}",
                 until=lambda o, v=value: o.status == 200 and str((o.data or {}).get("integer")) == str(v))
    ctx.output("attribute", attr)
    ctx.output("values", values)


def _delete_attribute_values(ctx: ToolContext) -> None:
    """Delete the value of an attribute on nodes of this session (each DELETE sent once) and read until it is gone."""
    p = ctx.params
    dim, level, attr, nodes = p["dimension"], p["level"], p["attribute"], [str(n) for n in p["nodes"]]
    _own_nodes(ctx, dim, nodes)
    for node in nodes:
        own_child(ctx, "attribute_value", f"{node}#{attr}", dim, delete=True)
        obj = Obj(dim, level, node, attr)
        key, path = resolve(ctx, "DELETE", obj)
        out = ctx.call(key, path=path, expect=(204,), once=True, label=f"delete value:{node}")
        if not out.dry:
            ctx.check(f"delete_value:{node}", out.ok, f"DELETE answered {out.status}" + (f" | {out.body[:200]}" if not out.ok else ""))
        read, read_path = by_names("GET", obj)
        gone = ctx.poll("dimension", read, path=read_path, headers=HIGHEST, until=lambda o: o.status in (204, 404),
                        timeout_s=p["timeout_s"], label=f"value gone {node}", soft=True)  # no value: 204 (spec, qa2)
        ctx.deleted("attribute_value", f"{node}#{attr}", out, gone=None if not ctx.live else bool(out.ok and gone and gone.ok),
                    parent={"kind": "dimension", "name": dim})


def _rename_child(ctx: ToolContext, kind: str, obj_of) -> None:
    """Rename a level or an attribute definition of this session (text body); the ledger follows the new name."""
    p = ctx.params
    dim, old, new = p["dimension"], p[kind], p["new_name"]
    own_child(ctx, kind, old, dim)
    if new == old:
        raise ToolError(f"{ctx.spec.name}: the new name is the current one.")
    key, path = resolve(ctx, "PUT", obj_of(dim, old), "/name")
    must(ctx, ctx.call(key, path=path, body=new, expect=(204,), retry_on=(404, 409), attempts=5, delay_s=2),
         f"rename {kind} {old} -> {new}")
    ctx.session.append({"type": "rename", "kind": kind, "name": old, "new": new, "parent": {"kind": "dimension", "name": dim},
                        "tool": ctx.spec.name, "invocation": ctx.invocation, "planned": not ctx.live})
    read, read_path = by_names("GET", obj_of(dim, new))
    ctx.poll("dimension", read, path=read_path, headers=HIGHEST, timeout_s=p["timeout_s"], label=f"renamed {new}")
    ctx.output("renamed", {old: new})


def _delete_child(ctx: ToolContext, kind: str, obj_of) -> None:
    """Delete a level or an attribute definition of this session (sent once) and read until 404."""
    p = ctx.params
    dim, name = p["dimension"], p[kind]
    own_child(ctx, kind, name, dim, delete=True)
    key, path = resolve(ctx, "DELETE", obj_of(dim, name))
    # 409 DIM-001010 'modified by another operation' right after other writes: a rejected delete changed nothing
    out = ctx.call(key, path=path, expect=(204,), retry_on=(409,), attempts=4, delay_s=5, label=f"delete {kind} {name}")
    if not out.dry:
        ctx.check(f"delete_{kind}", out.ok, f"DELETE answered {out.status}" + (f" | {out.body[:200]}" if not out.ok else ""))
    read, read_path = by_names("GET", obj_of(dim, name))
    gone = ctx.poll("dimension", read, path=read_path, headers=HIGHEST, until=lambda o: o.status == 404,
                    timeout_s=p["timeout_s"], label=f"{kind} gone", soft=True)
    ctx.deleted(kind, name, out, gone=None if not ctx.live else bool(out.ok and gone and gone.ok),
                parent={"kind": "dimension", "name": dim})


def _level_obj(dim: str, name: str) -> Obj:
    return Obj(dim, name)


def _attribute_obj(dim: str, name: str) -> Obj:
    return Obj(dim, attribute=name)


def _index_dimension(ctx: ToolContext) -> None:
    """Build the dimension's search index (EC only: indexing is flagged tenant-wide) and optionally index nodes (level
    route, or the dimension-level route without a level); the index delete is the cleanup. Searches go through an indexed
    hierarchy (search_nodes, bff_search_nodes)."""
    p = ctx.params
    dim, level = p["dimension"], p["level"]
    ctx.require("dimension", dim)
    if p["build"]:
        key, path = resolve(ctx, "POST", Obj(dim), "/index")
        out = must(ctx, ctx.call(key, path=path, body={}, expect=(200,)), "build index")
        ctx.created("dimension_index", dim, out, cleanup=("delete_dimension_index", {"dimension": dim}),
                    delete={"call": "dimension.deleteDimensionIndex_1", "path": {"dimName": dim}})
        read, read_path = resolve(ctx, "GET", Obj(dim), "/index")
        ctx.poll("dimension", read, path=read_path, headers=HIGHEST, timeout_s=p["timeout_s"], label="index")
    else:  # index more nodes of a dimension this session already indexed
        ctx.require("dimension_index", dim)
    for node in p["nodes"] or []:
        node_key, node_path = resolve(ctx, "POST", Obj(dim, level, str(node)), "/index")
        must(ctx, ctx.call(node_key, path=node_path, expect=(202,), label=f"index:{node}"), f"index node {node}")
    ctx.output("indexed", dim)


def _delete_dimension_index(ctx: ToolContext) -> None:
    dim = ctx.params["dimension"]
    ctx.require("dimension_index", dim, delete=True)
    key, path = resolve(ctx, "DELETE", Obj(dim), "/index")
    out = ctx.call(key, path=path, expect=(204, 404, 503), once=True)
    if not out.dry:
        ctx.check("delete_index", out.ok, f"DELETE index answered {out.status}")
    ctx.deleted("dimension_index", dim, out, gone=None if not ctx.live else out.ok)


ID_READS = tuple(by_names("GET", obj)[0] for obj in (Obj("d"), Obj("d", "l"), Obj("d", "l", "n"), Obj("d", node="n"),
                                                     Obj("d", attribute="a")))  # reads that learn an id by name
NODE_READS = ("dimension.getNodeMetadata_9", "dimension.getNodeMetadata_11")


def _ops(*groups: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(op for group in groups for op in group))


LEVEL_OPT = Param("level", "string", OPTIONAL_LEVEL, None)

TOOLS_MORE = [
    ToolSpec("rename_nodes", "dimension", "Rename nodes this session added (text body; level route, or the dimension-level "
             "route without a level; by name or id); the old name may stay reserved a few seconds (409, sent again).",
             "write-own", (DIM, LEVEL_OPT, Param("renames", "object", "{old name: new name}"), BY, ADDRESS, TIMEOUT),
             _rename_nodes, requires=("nodes",),
             operations=_ops(variants("PUT", DLN, "/name"), variants("PUT", DN, "/name"), NODE_READS, ID_READS),
             types=("e2e", "functional")),
    ToolSpec("delete_nodes", "dimension", "Delete nodes this session added (each DELETE sent once; level or dimension-level "
             "route; by name or id) and read until 404.",
             "write-own", (DIM, LEVEL_OPT, Param("names", "array", "node names (this session's)", items="string"), BY, ADDRESS,
                           TIMEOUT),
             _delete_nodes, requires=("nodes",),
             operations=_ops(variants("DELETE", DLN), variants("DELETE", DN), NODE_READS, ID_READS), types=("e2e", "functional")),
    ToolSpec("set_attributes", "dimension", "Define an integer node attribute on a dimension of this session (or use one it "
             "defined) and set it on nodes (level or dimension-level route; by name or id); reads each value back.",
             "write-own", (DIM, LEVEL_OPT, Param("attribute", "string", "attribute name", "A1"),
                           Param("values", "object", "{node name: integer value}"),
                           Param("define", "boolean", "create the attribute definition first", True), BY, ADDRESS, LOCALE, TIMEOUT),
             _set_attributes, requires=("nodes",), produces=("attribute", "attribute_value"), cleanup="delete_dimension",
             operations=_ops(variants("POST", D, "/node-attributes"), variants("PUT", DLNA), variants("PUT", DNA),
                             variants("GET", DLNA), variants("GET", DNA), ID_READS), types=("e2e", "functional")),
    ToolSpec("delete_attribute_values", "dimension", "Delete the value of an attribute on nodes of this session (each DELETE "
             "sent once; level or dimension-level route; by name or id) and read until it is gone.",
             "write-own", (DIM, LEVEL_OPT, Param("attribute", "string", "attribute name (this session's)", "A1"),
                           Param("nodes", "array", "nodes whose value is deleted (set by set_attributes)", items="string"),
                           BY, ADDRESS, TIMEOUT),
             _delete_attribute_values, requires=("attribute_value",),
             operations=_ops(variants("DELETE", DLNA), variants("DELETE", DNA), variants("GET", DLNA)[:1],
                             variants("GET", DNA)[:1], ID_READS), types=("e2e", "functional")),
    ToolSpec("rename_level", "dimension", "Rename a level of a dimension of this session (text body; by name or id); the "
             "ledger follows the new name.",
             "write-own", (DIM, Param("level", "string", "level (this session's)"), Param("new_name", "string", "new level name"),
                           BY, ADDRESS, TIMEOUT),
             lambda ctx: _rename_child(ctx, "level", _level_obj), requires=("level",),
             operations=_ops(variants("PUT", DL, "/name"), ID_READS), types=("e2e", "functional")),
    ToolSpec("delete_level", "dimension", "Delete a level of a dimension of this session (sent once; by name or id) and read "
             "until 404.",
             "write-own", (DIM, Param("level", "string", "level (this session's)"), BY, ADDRESS, TIMEOUT),
             lambda ctx: _delete_child(ctx, "level", _level_obj), requires=("level",),
             operations=_ops(variants("DELETE", DL), ID_READS), types=("e2e", "functional")),
    ToolSpec("rename_attribute", "dimension", "Rename an attribute definition of this session (text body; by name or id); "
             "the ledger follows the new name.",
             "write-own", (DIM, Param("attribute", "string", "attribute (this session's)"),
                           Param("new_name", "string", "new attribute name"), BY, ADDRESS, TIMEOUT),
             lambda ctx: _rename_child(ctx, "attribute", _attribute_obj), requires=("attribute",),
             operations=_ops(variants("PUT", DDEF, "/name"), ID_READS), types=("e2e", "functional")),
    ToolSpec("delete_attribute", "dimension", "Delete an attribute definition of this session (sent once; by name or id) and "
             "read until 404.",
             "write-own", (DIM, Param("attribute", "string", "attribute (this session's)"), BY, ADDRESS, TIMEOUT),
             lambda ctx: _delete_child(ctx, "attribute", _attribute_obj), requires=("attribute",),
             operations=_ops(variants("DELETE", DDEF), ID_READS), types=("e2e", "functional")),
    ToolSpec("index_dimension", "dimension", "EC accounts only: build the search index of a dimension of this session (and "
             "index nodes: level or dimension-level route; by name or id); its delete is the session's cleanup.",
             "write-own", (DIM, Param("level", "string", "level of the nodes to index (None: the dimension-level route)", None),
                           Param("nodes", "array", "node names to index (202 each)", None, items="string"),
                           Param("build", "boolean", "build the dimension index first (false: index more nodes of a dimension "
                                 "this session indexed)", True), BY, ADDRESS, TIMEOUT),
             _index_dimension, requires=("dimension", "nodes"), produces=("dimension_index",), cleanup="delete_dimension_index",
             ec_only=True, operations=_ops(variants("POST", D, "/index"), variants("GET", D, "/index"),
                                           variants("POST", DLN, "/index"), variants("POST", DN, "/index"), ID_READS),
             types=("e2e", "functional")),
    ToolSpec("delete_dimension_index", "dimension", "EC accounts only: delete the search index this session built (sent once; "
             "by name or id).",
             "write-own", (DIM, BY, ADDRESS), _delete_dimension_index, requires=("dimension_index",), ec_only=True,
             operations=variants("DELETE", D, "/index"), types=("e2e", "functional")),
]

TOOLS = [
    ToolSpec("create_dimension", "dimension", "Create one dimension and its levels (aspects), named with the run tag.",
             "write-own", (Param("name", "string", "dimension name (must carry the run tag)", "${tag}_D"),
                           Param("levels", "array", "level names, upper level first", ["L1"], items="string"),
                           LOCALE,
                           Param("locales", "array", "locales the dimension declares besides the default (labels in other "
                                 "locales are dropped)", None, items="string"),
                           Param("wait_for", "array", "consumer services to wait for (prontoui)", [], items="string"), BY, ADDRESS,
                           TIMEOUT),
             _create_dimension, produces=("dimension", "level"), cleanup="delete_dimension",
             operations=_ops(("dimension.createDimension",), variants("POST", D, "/aspects"),
                             ("dimension.getDimensionMetadata_1", "prontoui.retrieveDimensionByName")),
             component="create_dimension", types=("e2e", "functional")),
    ToolSpec("add_nodes", "dimension", "Add n nodes (or the given names) to one level of a dimension of this session (batch, "
             "or one request per node with single; by name or id); child levels name their parent nodes (create the parents "
             "first). Creating nodes needs a level: dimension_route probes the dimension-level create routes instead, which "
             "answer the documented 400 DIM-001207 and create nothing.",
             "write-own", (DIM, Param("level", "string", "level (aspect) name (required unless dimension_route)", None),
                           Param("count", "integer", "how many nodes (named <prefix><start..>)", None, minimum=1, maximum=50000),
                           Param("names", "array", "explicit node names instead of count", None, items="string"),
                           Param("prefix", "string", "node name prefix", "N"),
                           Param("start", "integer", "first number", 1, minimum=0),
                           Param("parent_level", "string", "upper level of the parents", None),
                           Param("parents", "array", "parent node names, assigned round-robin", None, items="string"),
                           Param("batch_size", "integer", "nodes per request", 100, minimum=1, maximum=1000),
                           Param("single", "boolean", "one request per node (the single-node route; at most 100 nodes)", False),
                           Param("dimension_route", "boolean", "probe: one request to the dimension-level create route (no "
                                 "level in the URI; with single the single-node route); documented answer 400 DIM-001207, "
                                 f"nothing is created (verified-behavior {NEEDS_LEVEL})", False),
                           BY, ADDRESS, LOCALE, TIMEOUT),
             _add_nodes, requires=("dimension", "level"), produces=("nodes",), cleanup="delete_dimension",
             operations=_ops(variants("POST", DL, "/nodes/batch"), variants("POST", DL, "/nodes"), ("dimension.getNodeMetadata_9",),
                             ID_READS, variants("POST", D, "/nodes"), variants("POST", D, "/nodes/batch")),
             component="add_nodes_batch", types=("e2e", "functional")),
    ToolSpec("create_hierarchy", "dimension", "Create a hierarchy over levels of a dimension of this session (by name or id).",
             "write-own", (DIM, Param("name", "string", "hierarchy name (must carry the run tag)", "${tag}_H"),
                           Param("levels", "array", "levels of the hierarchy (levels of the dimension)", items="string"),
                           BY, ADDRESS, LOCALE, TIMEOUT),
             _create_hierarchy, requires=("dimension", "level", "nodes"), produces=("hierarchy",), cleanup="delete_hierarchy",
             operations=_ops(variants("POST", D, "/hierarchies"), ("dimension.accessDefaultHierarchy_1",)),
             component="create_hierarchy", types=("e2e", "functional")),
    ToolSpec("update_hierarchy_levels", "dimension", "New levels and label of a hierarchy this session created (addressed as "
             "a dimension, by its name or id) and read its levels until they show.",
             "write-own", (Param("name", "string", "hierarchy name (ledger)"),
                           Param("levels", "array", "levels of the hierarchy (levels of its dimension)", items="string"),
                           Param("label", "string", "new label (default: '<name> updated')", None),
                           Param("by", "string", "address the hierarchy by its name or by its id (the ledger's)", "name",
                                 enum=WAYS), LOCALE, TIMEOUT),
             _update_hierarchy_levels, requires=("hierarchy",),
             operations=("dimension.updateHierarchyLevels_1", "dimension.updateHierarchyLevels", "dimension.listAspects_1"),
             types=("e2e", "functional")),
    ToolSpec("delete_hierarchy", "dimension", "Delete a hierarchy this session created (sent once) and check it is gone.",
             "write-own", (DIM, Param("name", "string", "hierarchy name (ledger)"), TIMEOUT),
             _delete_hierarchy, requires=("hierarchy",),
             operations=("dimension.deleteHierarchyByName", "dimension.accessDefaultHierarchy_1"),
             component="delete_hierarchy", types=("e2e", "functional")),
    ToolSpec("read_dimension", "dimension", "Read a dimension and, on request, a level, a node (level or dimension-level "
             "route), an attribute definition or a node's attribute value, lists (levels, attributes, values, hierarchies, "
             "the tenant's search index), a batch of nodes by names or ids and a batch resolve of nodes of any dimensions; "
             "every object by name or by id, at the chosen consistency.",
             "read", (Param("name", "string", "dimension name (any: datasets are read-only, reading is fine)"),
                      Param("level", "string", "level (read it alone, or the level of the node)", None),
                      Param("node", "string", "node name", None),
                      Param("attribute", "string", "attribute definition (with node: that node's value)", None),
                      Param("list", "array", "lists to read: levels, attributes, values (of node), hierarchies (the default "
                            "hierarchy; none configured: 404 DIM-010006, output None), index (GET /index: the tenant's "
                            "search index; 404 when there is none)", None, items="string"),
                      Param("nodes", "array", "node names to read in one batch (by names, or by ids with node addressed by id)",
                            None, items="string"),
                      Param("resolve", "array", "nodes of any dimensions to resolve in one batch: [{dimension, node, "
                            "address?: {dimension: name|id, node: name|id}}] (POST /dimensions/resolve)", None, items="object"),
                      Param("consistency", "string", "pros-dimension-consistency", "HIGHEST", enum=("HIGHEST", "DEFAULT", "")),
                      Param("expect_status", "array", "accepted statuses", [200], items="integer"), BY, ADDRESS),
             _read_dimension, requires=("dimension",),
             operations=_ops(*(variants("GET", layout) for layout in (D, DL, DLN, DN, DDEF, DLNA, DNA)),
                             variants("GET", D, "/aspects"), variants("GET", D, "/node-attributes"),
                             variants("GET", D, "/hierarchies"), variants("GET", DLN, "/attributes"),
                             variants("GET", DN, "/attributes"), variants("POST", DL, "/nodes/name"),
                             variants("POST", DL, "/nodes/id"), variants("POST", D, "/nodes/name"),
                             variants("POST", D, "/nodes/id"), ("dimension.batchResolve", "dimension.getIndex")),
             component="read_dimension", types=("functional", "smoke", "e2e")),
    ToolSpec("search_nodes", "dimension", "Search the nodes of one level (or of the whole hierarchy without a level) through a "
             "hierarchy: advanced search, or the simple query string (simple); by name or id. Search reads the built search "
             "index: without indexing (index_dimension, EC accounts only) it answers 404 DIM-010006.",
             "read", (Param("dimension", "string", "hierarchy name (the search root; an indexed hierarchy)"),
                      Param("level", "string", "level name (None: the whole hierarchy)", None),
                      Param("query", "string", "search term"), Param("page_size", "integer", "page size", 50, minimum=1, maximum=500),
                      Param("expect_min", "integer", "minimum hits expected", None, minimum=0),
                      Param("simple", "boolean", "GET .../nodes?q= (simple query string) instead of the advanced search", False),
                      Param("wait_s", "number", "read until expect_min hits, up to this many seconds (after indexing)", 0.0,
                            minimum=0, maximum=900), BY, ADDRESS),
             _search_nodes, requires=("hierarchy",),
             operations=_ops(variants("POST", DL, "/nodes/search"), variants("POST", D, "/nodes/search"),
                             variants("GET", DL, "/nodes"), variants("GET", D, "/nodes"), ID_READS),
             component="search_nodes", types=("functional", "e2e"),
             notes="verified-behavior dimension-search-needs-index: DIM-010006 'Hierarchy for X not found or configured' "
                   "until the hierarchy is indexed (qa2 2026-11-28, own dimension and dataset1 DIM1)"),
    ToolSpec("delete_dimension", "dimension", "Delete a dimension this session created (its levels and nodes go with it; by "
             "name or id) and check it is gone at HIGHEST.",
             "write-own", (Param("name", "string", "dimension name (ledger)"), BY, ADDRESS, TIMEOUT),
             _delete_dimension, requires=("dimension",),
             operations=_ops(variants("DELETE", D), ("dimension.getDimensionMetadata_1",)),
             component="delete_dimension", types=("e2e", "functional")),
]

TOOLS += TOOLS_MORE
