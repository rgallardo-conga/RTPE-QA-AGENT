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
    out = must(ctx, ctx.call("dimension.createDimension", body={"name": name, "defaultLocale": locale,
                                                                 "labels": labels(name, locale)}, expect=(201,)), "create dimension")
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
    out = must(ctx, ctx.call("dimension.searchAdvanced_4", path={"dimName": p["dimension"], "aspectName": p["level"]}, body=body,
                             headers=HIGHEST, expect=(200,)), "search nodes")
    if not out.dry:
        data = out.data or {}
        items = data.get("nodes") or data.get("content") or data.get("results") or (data if isinstance(data, list) else [])
        ctx.output("hits", len(items) if isinstance(items, list) else None)
        if p["expect_min"] is not None:
            n = len(items) if isinstance(items, list) else 0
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

TOOLS = [
    ToolSpec("create_dimension", "dimension", "Create one dimension and its levels (aspects), named with the run tag.",
             "write-own", (Param("name", "string", "dimension name (must carry the run tag)", "${tag}_D"),
                           Param("levels", "array", "level names, upper level first", ["L1"], items="string"),
                           LOCALE,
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
                      Param("expect_min", "integer", "minimum hits expected", None, minimum=0)),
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
