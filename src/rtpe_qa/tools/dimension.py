"""Dimension tools: one dimension with its levels, n nodes per level, hierarchies, reads, searches and deletes.

Payloads are the ones the lifecycle recipes verified live in qa2 (catalog/lifecycles.yaml fixtures). Reads after a
write use pros-dimension-consistency: HIGHEST; a dimension write reaches the other services later, so creates poll
until consistent and record time_to_consistency_ms.
"""

from __future__ import annotations

from .common import HIGHEST, LOCALE, chunks, labels, must, names_from
from .core import Param, ToolContext, ToolError, ToolSpec

DIM = Param("dimension", "string", "name of a dimension this session created (ledger)")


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
        lo = must(ctx, ctx.call("dimension.createAspect_1", path={"dimName": name}, body={"name": level, "labels": labels(level, locale)},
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


def _add_nodes(ctx: ToolContext) -> None:
    p = ctx.params
    dim, level = p["dimension"], p["level"]
    ctx.require("dimension", dim)
    names = names_from(ctx, p["names"], p["count"], p["prefix"], p["start"])
    parents = p["parents"] or []
    if parents and not p["parent_level"]:
        raise ToolError("add_nodes: parents need parent_level (the upper level, created first).")
    nodes = []
    for i, name in enumerate(names):
        ancestors = [{"aspectName": p["parent_level"], "nodeName": str(parents[i % len(parents)])}] if parents else []
        nodes.append({"name": name, "labels": labels(name, p["locale"]), "ancestors": ancestors})
    for n, batch in enumerate(chunks(nodes, p["batch_size"]), start=1):
        out = must(ctx, ctx.call("dimension.createDimensionNodesBatch_4", path={"dimName": dim, "aspectName": level},
                                 body={"nodes": batch}, expect=(200,), retry_on=(404,), attempts=5, delay_s=2,
                                 label=f"nodes_batch_{n}"), f"add nodes batch {n}")
        ctx.created("nodes", f"{dim}/{level}/batch{n}", out, names=[x["name"] for x in batch],
                    parent={"kind": "dimension", "name": dim, "level": level})
    ctx.output("dimension", dim)
    ctx.output("level", level)
    ctx.output("nodes", names if len(names) <= 50 else names[:25] + ["..."] + names[-5:])
    ctx.output("count", len(names))
    for node in dict.fromkeys([names[0], names[-1]]):
        ctx.poll("dimension", "dimension.getNodeMetadata_9", path={"dimName": dim, "aspectName": level, "nodeName": node},
                 headers=HIGHEST, timeout_s=p["timeout_s"], label=f"node {node}")


def _create_hierarchy(ctx: ToolContext) -> None:
    p = ctx.params
    dim, name = p["dimension"], p["name"]
    ctx.require("dimension", dim)
    body = {"name": name, "defaultLocale": p["locale"], "locales": [p["locale"]], "labels": labels(name, p["locale"]),
            "levels": [{"name": level} for level in p["levels"]]}
    out = must(ctx, ctx.call("dimension.createHierarchy_1", path={"dimName": dim}, body=body, expect=(201,),
                             retry_on=(404,), attempts=5, delay_s=2), "create hierarchy")
    hid = ctx.capture(out, "id", "hierarchy_id", required=False)
    ctx.created("hierarchy", name, out, id=hid, parent={"kind": "dimension", "name": dim},
                cleanup=("delete_hierarchy", {"dimension": dim, "name": name}),
                delete={"call": "dimension.deleteHierarchyByName", "path": {"dimName": dim, "hierarchyName": name}})
    ctx.output("name", name)
    ctx.output("id", hid)
    ctx.poll("dimension", "dimension.accessDefaultHierarchy_1", path={"dimName": name}, headers=HIGHEST, timeout_s=p["timeout_s"])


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
    p = ctx.params
    headers = {"pros-dimension-consistency": p["consistency"]} if p["consistency"] else None
    out = must(ctx, ctx.call("dimension.getDimensionMetadata_1", path={"dimName": p["name"]}, headers=headers,
                             expect=tuple(p["expect_status"])), "read dimension")
    if out.dry or not isinstance(out.data, dict):
        return
    ctx.output("id", out.data.get("id"))
    ctx.output("levels", [a.get("name") for a in out.data.get("aspects") or [] if isinstance(a, dict)])
    if p["node"]:
        if not p["level"]:
            raise ToolError("read_dimension: node needs level.")
        node = must(ctx, ctx.call("dimension.getNodeMetadata_9", path={"dimName": p["name"], "aspectName": p["level"],
                                                                       "nodeName": p["node"]}, headers=headers), "read node")
        if isinstance(node.data, dict):
            ctx.output("node_id", node.data.get("id"))


def _search_nodes(ctx: ToolContext) -> None:
    p = ctx.params
    body = {"query": {"query": p["query"]}, "options": {"pageSize": p["page_size"], "pageNumber": 1}}
    path = {"dimName": p["dimension"], "aspectName": p["level"]}

    def hits(o) -> list:
        data = o.data or {}
        items = data.get("nodes") or data.get("content") or data.get("results") or data.get("data") or (data if isinstance(data, list) else [])
        return items if isinstance(items, list) else []

    if p["wait_s"]:  # right after indexing the search answers 0 hits for a while (qa2 2026-11-28)
        out = ctx.poll("dimension", "dimension.searchAdvanced_4", path=path, body=body, headers=HIGHEST, timeout_s=p["wait_s"],
                       label="search hits", until=lambda o: o.status == 200 and len(hits(o)) >= (p["expect_min"] or 1))
    else:
        out = must(ctx, ctx.call("dimension.searchAdvanced_4", path=path, body=body, headers=HIGHEST, expect=(200,)), "search nodes")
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
    out = must(ctx, ctx.call("dimension.deleteDimension_1", path={"dimName": name}, expect=(204,), retry_on=(409,),
                             attempts=4, delay_s=5), "delete dimension")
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
        must(ctx, ctx.call("dimension.renameNode_9", path={"dimName": dim, "aspectName": level, "nodeName": old}, body=new,
                           expect=(204,), retry_on=(409,), attempts=5, delay_s=3, label=f"rename:{old}->{new}"), f"rename {old}")
        ctx.session.append({"type": "rename", "kind": "node", "name": old, "new": new, "parent": {"kind": "dimension", "name": dim},
                            "tool": ctx.spec.name, "invocation": ctx.invocation, "planned": not ctx.live})
        ctx.poll("dimension", "dimension.getNodeMetadata_9", path={"dimName": dim, "aspectName": level, "nodeName": new},
                 headers=HIGHEST, timeout_s=p["timeout_s"], label=f"renamed {new}")
    ctx.output("renamed", renames)


def _delete_nodes(ctx: ToolContext) -> None:
    p = ctx.params
    dim, level, names = p["dimension"], p["level"], [str(n) for n in p["names"]]
    _own_nodes(ctx, dim, names)
    for name in names:
        out = ctx.call("dimension.deleteNode_9", path={"dimName": dim, "aspectName": level, "nodeName": name}, expect=(204,),
                       once=True, label=f"delete:{name}")
        if not out.dry:
            ctx.check(f"delete:{name}", out.ok, f"DELETE answered {out.status}")
        gone = ctx.poll("dimension", "dimension.getNodeMetadata_9", path={"dimName": dim, "aspectName": level, "nodeName": name},
                        headers=HIGHEST, until=lambda o: o.status == 404, timeout_s=p["timeout_s"], label=f"gone {name}", soft=True)
        ctx.deleted("node", name, out, gone=None if not ctx.live else bool(out.ok and gone and gone.ok),
                    parent={"kind": "dimension", "name": dim})


def _set_attributes(ctx: ToolContext) -> None:
    """Define an integer attribute on a dimension of this session and set it on nodes (typed JSON value: verified-behavior
    dimension-attribute-value-media), then read each value back. Attributes go with the dimension."""
    p = ctx.params
    dim, level, attr = p["dimension"], p["level"], p["attribute"]
    values = {str(k): int(v) for k, v in (p["values"] or {}).items()}
    _own_nodes(ctx, dim, list(values))
    if p["define"]:
        out = must(ctx, ctx.call("dimension.createAttributeDefinition_1", path={"dimName": dim},
                                 body={"name": attr, "labels": labels(attr, p["locale"]),
                                       "constraints": {"type": "integer-constraints", "min": 0}},
                                 expect=(201,), retry_on=(404,), attempts=5, delay_s=2), "define attribute")
        ctx.created("attribute", attr, out, parent={"kind": "dimension", "name": dim})
        ctx.poll("dimension", "dimension.getAttributeDefinitionMetadata_3", path={"dimName": dim, "attributeName": attr},
                 headers=HIGHEST, timeout_s=p["timeout_s"], label=f"attribute {attr}")
    for node, value in values.items():
        path = {"dimName": dim, "aspectName": level, "nodeName": node, "attributeName": attr}
        must(ctx, ctx.call("dimension.updateAttributeValue_19", path=path, body={"type": "integer", "integer": str(value)},
                           expect=(204,), label=f"value:{node}"), f"set {attr} on {node}")
        ctx.poll("dimension", "dimension.getAttributeValue_19", path=path, headers=HIGHEST, timeout_s=p["timeout_s"],
                 label=f"value {node}", until=lambda o, v=value: o.status == 200 and str((o.data or {}).get("integer")) == str(v))
    ctx.output("attribute", attr)
    ctx.output("values", values)


def _index_dimension(ctx: ToolContext) -> None:
    """Build the dimension's search index (EC only: indexing is flagged tenant-wide) and optionally index nodes; the
    index delete is the cleanup. Searches go through an indexed hierarchy (search_nodes, bff_search_nodes)."""
    p = ctx.params
    dim, level = p["dimension"], p["level"]
    ctx.require("dimension", dim)
    out = must(ctx, ctx.call("dimension.upsertDimensionIndexV2_1", path={"dimName": dim}, body={}, expect=(200,)), "build index")
    ctx.created("dimension_index", dim, out, cleanup=("delete_dimension_index", {"dimension": dim}),
                delete={"call": "dimension.deleteDimensionIndex_1", "path": {"dimName": dim}})
    ctx.poll("dimension", "dimension.getDimensionIndex_1", path={"dimName": dim}, headers=HIGHEST, timeout_s=p["timeout_s"],
             label="index")
    for node in p["nodes"] or []:
        if not level:
            raise ToolError("index_dimension: nodes need level.")
        must(ctx, ctx.call("dimension.indexNodeEndpoint_9", path={"dimName": dim, "aspectName": level, "nodeName": str(node)},
                           expect=(202,), label=f"index:{node}"), f"index node {node}")
    ctx.output("indexed", dim)


def _delete_dimension_index(ctx: ToolContext) -> None:
    dim = ctx.params["dimension"]
    ctx.require("dimension_index", dim, delete=True)
    out = ctx.call("dimension.deleteDimensionIndex_1", path={"dimName": dim}, expect=(204, 404, 503), once=True)
    if not out.dry:
        ctx.check("delete_index", out.ok, f"DELETE index answered {out.status}")
    ctx.deleted("dimension_index", dim, out, gone=None if not ctx.live else out.ok)


TOOLS_MORE = [
    ToolSpec("rename_nodes", "dimension", "Rename nodes this session added (level route, text body); the old name may stay "
             "reserved a few seconds (409, sent again).",
             "write-own", (DIM, Param("level", "string", "level (aspect) name"),
                           Param("renames", "object", "{old name: new name}"), TIMEOUT),
             _rename_nodes, requires=("nodes",), operations=("dimension.renameNode_9", "dimension.getNodeMetadata_9"),
             types=("e2e", "functional")),
    ToolSpec("delete_nodes", "dimension", "Delete nodes this session added (each DELETE sent once) and read until 404.",
             "write-own", (DIM, Param("level", "string", "level (aspect) name"),
                           Param("names", "array", "node names (this session's)", items="string"), TIMEOUT),
             _delete_nodes, requires=("nodes",), operations=("dimension.deleteNode_9", "dimension.getNodeMetadata_9"),
             types=("e2e", "functional")),
    ToolSpec("set_attributes", "dimension", "Define an integer node attribute on a dimension of this session and set it on "
             "nodes; reads each value back.",
             "write-own", (DIM, Param("level", "string", "level (aspect) name"),
                           Param("attribute", "string", "attribute name", "A1"),
                           Param("values", "object", "{node name: integer value}"),
                           Param("define", "boolean", "create the attribute definition first", True), LOCALE, TIMEOUT),
             _set_attributes, requires=("nodes",), produces=("attribute",), cleanup="delete_dimension",
             operations=("dimension.createAttributeDefinition_1", "dimension.getAttributeDefinitionMetadata_3",
                         "dimension.updateAttributeValue_19", "dimension.getAttributeValue_19"), types=("e2e", "functional")),
    ToolSpec("index_dimension", "dimension", "EC accounts only: build the search index of a dimension of this session (and "
             "index nodes); its delete is the session's cleanup.",
             "write-own", (DIM, Param("level", "string", "level of the nodes to index", None),
                           Param("nodes", "array", "node names to index (202 each)", None, items="string"), TIMEOUT),
             _index_dimension, requires=("dimension", "nodes"), produces=("dimension_index",), cleanup="delete_dimension_index",
             ec_only=True, operations=("dimension.upsertDimensionIndexV2_1", "dimension.getDimensionIndex_1",
                                       "dimension.indexNodeEndpoint_9"), types=("e2e", "functional")),
    ToolSpec("delete_dimension_index", "dimension", "EC accounts only: delete the search index this session built (sent once).",
             "write-own", (DIM,), _delete_dimension_index, requires=("dimension_index",), ec_only=True,
             operations=("dimension.deleteDimensionIndex_1",), types=("e2e", "functional")),
]

TOOLS = [
    ToolSpec("create_dimension", "dimension", "Create one dimension and its levels (aspects), named with the run tag.",
             "write-own", (Param("name", "string", "dimension name (must carry the run tag)", "${tag}_D"),
                           Param("levels", "array", "level names, upper level first", ["L1"], items="string"),
                           LOCALE,
                           Param("locales", "array", "locales the dimension declares besides the default (labels in other "
                                 "locales are dropped)", None, items="string"),
                           Param("wait_for", "array", "consumer services to wait for (prontoui)", [], items="string"), TIMEOUT),
             _create_dimension, produces=("dimension", "level"), cleanup="delete_dimension",
             operations=("dimension.createDimension", "dimension.createAspect_1", "dimension.getDimensionMetadata_1",
                         "prontoui.retrieveDimensionByName"),
             component="create_dimension", types=("e2e", "functional")),
    ToolSpec("add_nodes", "dimension", "Add n nodes (or the given names) to one level of a dimension of this session; "
             "child levels name their parent nodes (create the parents first).",
             "write-own", (DIM, Param("level", "string", "level (aspect) name"),
                           Param("count", "integer", "how many nodes (named <prefix><start..>)", None, minimum=1, maximum=50000),
                           Param("names", "array", "explicit node names instead of count", None, items="string"),
                           Param("prefix", "string", "node name prefix", "N"),
                           Param("start", "integer", "first number", 1, minimum=0),
                           Param("parent_level", "string", "upper level of the parents", None),
                           Param("parents", "array", "parent node names, assigned round-robin", None, items="string"),
                           Param("batch_size", "integer", "nodes per request", 100, minimum=1, maximum=1000),
                           LOCALE, TIMEOUT),
             _add_nodes, requires=("dimension", "level"), produces=("nodes",), cleanup="delete_dimension",
             operations=("dimension.createDimensionNodesBatch_4", "dimension.getNodeMetadata_9"),
             component="add_nodes_batch", types=("e2e", "functional")),
    ToolSpec("create_hierarchy", "dimension", "Create a hierarchy over levels of a dimension of this session.",
             "write-own", (DIM, Param("name", "string", "hierarchy name (must carry the run tag)", "${tag}_H"),
                           Param("levels", "array", "levels of the hierarchy (levels of the dimension)", items="string"),
                           LOCALE, TIMEOUT),
             _create_hierarchy, requires=("dimension", "level", "nodes"), produces=("hierarchy",), cleanup="delete_hierarchy",
             operations=("dimension.createHierarchy_1", "dimension.accessDefaultHierarchy_1"),
             component="create_hierarchy", types=("e2e", "functional")),
    ToolSpec("delete_hierarchy", "dimension", "Delete a hierarchy this session created (sent once) and check it is gone.",
             "write-own", (DIM, Param("name", "string", "hierarchy name (ledger)"), TIMEOUT),
             _delete_hierarchy, requires=("hierarchy",),
             operations=("dimension.deleteHierarchyByName", "dimension.accessDefaultHierarchy_1"),
             component="delete_hierarchy", types=("e2e", "functional")),
    ToolSpec("read_dimension", "dimension", "Read a dimension (and optionally one node) at the chosen consistency.",
             "read", (Param("name", "string", "dimension name (any: datasets are read-only, reading is fine)"),
                      Param("level", "string", "level of the node", None), Param("node", "string", "node name", None),
                      Param("consistency", "string", "pros-dimension-consistency", "HIGHEST", enum=("HIGHEST", "DEFAULT", "")),
                      Param("expect_status", "array", "accepted statuses", [200], items="integer")),
             _read_dimension, requires=("dimension",), operations=("dimension.getDimensionMetadata_1", "dimension.getNodeMetadata_9"),
             component="read_dimension", types=("functional", "smoke", "e2e")),
    ToolSpec("search_nodes", "dimension", "Search the nodes of one level through a hierarchy (advanced search). Search reads "
             "the built search index: without indexing (index_dimension, EC accounts only) it answers 404 DIM-010006.",
             "read", (Param("dimension", "string", "hierarchy name (the search root; an indexed hierarchy)"),
                      Param("level", "string", "level name"),
                      Param("query", "string", "search term"), Param("page_size", "integer", "page size", 50, minimum=1, maximum=500),
                      Param("expect_min", "integer", "minimum hits expected", None, minimum=0),
                      Param("wait_s", "number", "read until expect_min hits, up to this many seconds (after indexing)", 0.0,
                            minimum=0, maximum=900)),
             _search_nodes, requires=("hierarchy",), operations=("dimension.searchAdvanced_4",),
             component="search_nodes", types=("functional", "e2e"),
             notes="verified-behavior dimension-search-needs-index: DIM-010006 'Hierarchy for X not found or configured' "
                   "until the hierarchy is indexed (qa2 2026-11-28, own dimension and dataset1 DIM1)"),
    ToolSpec("delete_dimension", "dimension", "Delete a dimension this session created (its levels and nodes go with it) "
             "and check it is gone at HIGHEST.",
             "write-own", (Param("name", "string", "dimension name (ledger)"), TIMEOUT),
             _delete_dimension, requires=("dimension",), operations=("dimension.deleteDimension_1", "dimension.getDimensionMetadata_1"),
             component="delete_dimension", types=("e2e", "functional")),
]

TOOLS += TOOLS_MORE
