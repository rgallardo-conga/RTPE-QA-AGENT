"""Route variants of the dimension service. Every object on a dimension path (the dimension, a level, a node, an attribute)
can be addressed by name or by id, and the service has one route per combination (dimension 2, level 4, node 8 on the
level route and 4 on the dimension-level route, node attribute values 16 and 8, attribute definitions 4). Tools take
`by` (every object the same way) and `address` (per object, wins over `by`) and send the operation of exactly that path
(specs/); `variants` lists every operation a tool can reach for its ToolSpec.

Ids of write targets come from this session's ledger: the ids its creates returned (dimension, levels, attribute
definitions) or, for objects whose create returns none (nodes created in a batch), the id read once from the object this
session created, by its exact name, at HIGHEST consistency, then kept in the ledger (`type: id` records). Targets never
come from a list or a search. Read tools may address any dimension (reads change nothing) and read its ids the same way.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from .. import openapi
from .common import HIGHEST
from .core import Param, ToolContext, ToolError

SEGMENTS = {  # segment -> (path word, name parameter, id parameter)
    "dimension": ("dimensions", "dimName", "dimID"),
    "level": ("aspects", "aspectName", "aspectID"),
    "node": ("nodes", "nodeName", "nodeID"),
    "attribute": ("attributes", "attributeName", "attributeId"),        # a node's attribute value
    "definition": ("node-attributes", "attributeName", "attributeId"),  # an attribute definition of the dimension
}
OBJECTS = ("dimension", "level", "node", "attribute")  # the keys of `address` (attribute: definition or value)
WAYS = ("name", "id")

BY = Param("by", "string", "address the objects on the path by name or by id (ids: the ones this session's creates "
           "returned, or read once from its own object by name)", "name", enum=WAYS)
ADDRESS = Param("address", "object", "per object, wins over by: {dimension|level|node|attribute: name|id}, e.g. "
                "{\"level\": \"id\"} addresses the level by id and the rest as `by` says", None)


@dataclass(frozen=True)
class Obj:
    """An object on a dimension path: the dimension, and below it a level, a node (with or without its level: the level
    route or the dimension-level route) and an attribute (a node's value with a node, the definition without)."""
    dimension: str
    level: str | None = None
    node: str | None = None
    attribute: str | None = None

    def chain(self) -> list[tuple[str, str]]:
        out = [("dimension", self.dimension)]
        if self.level is not None:
            out.append(("level", self.level))
        if self.node is not None:
            out.append(("node", self.node))
        if self.attribute is not None:
            out.append(("attribute" if self.node is not None else "definition", self.attribute))
        return out

    def shown(self) -> str:
        return "/".join(name for _, name in self.chain())


@lru_cache(maxsize=1)
def _routes() -> dict[tuple[str, str], str]:
    return {(o.method, o.path): o.key for o in openapi.load_operations() if o.service == "dimension"}


def _template(layout: tuple[str, ...], ways: tuple[str, ...], suffix: str) -> str:
    parts = []
    for seg, way in zip(layout, ways):
        word, name_param, id_param = SEGMENTS[seg]
        parts.append(f"/{word}/id/{{{id_param}}}" if way == "id" else f"/{word}/name/{{{name_param}}}")
    return "".join(parts) + suffix


def variants(method: str, layout: tuple[str, ...], suffix: str = "") -> tuple[str, ...]:
    """Every operation of a route family: one per name/id combination that specs/ has."""
    out = []
    for ways in itertools.product(WAYS, repeat=len(layout)):
        key = _routes().get((method, _template(layout, ways, suffix)))
        if key and key not in out:
            out.append(key)
    return tuple(out)


def ways(ctx: ToolContext) -> dict[str, str]:
    """How each object is addressed: `address` per object, else `by` (default by name)."""
    default = ctx.params.get("by") or "name"
    given = ctx.params.get("address") or {}
    if not isinstance(given, dict):
        raise ToolError(f"{ctx.spec.name}: address must be an object such as {{\"level\": \"id\"}}.")
    bad = {k: v for k, v in given.items() if k not in OBJECTS or v not in WAYS}
    if bad:
        raise ToolError(f"{ctx.spec.name}: address {bad} is invalid: keys {', '.join(OBJECTS)}, values name or id.")
    return {k: str(given.get(k, default)) for k in OBJECTS}


def resolve(ctx: ToolContext, method: str, obj: Obj, suffix: str = "", *, owned: bool = True,
            extra: dict[str, str] | None = None) -> tuple[str, dict[str, str]]:
    """(operation key, path values) of `method` on `obj` + suffix, addressed as the tool's `by`/`address` say."""
    how = ways(ctx)
    chain = obj.chain()
    layout = tuple(seg for seg, _ in chain)
    chosen = tuple(how["attribute" if seg == "definition" else seg] for seg in layout)
    template = _template(layout, chosen, suffix)
    key = _routes().get((method, template))
    if key is None:
        raise ToolError(f"{ctx.spec.name}: the dimension service has no route {method} {template} (specs/).")
    path: dict[str, str] = {}
    for i, ((seg, name), way) in enumerate(zip(chain, chosen)):
        _, name_param, id_param = SEGMENTS[seg]
        if way == "id":
            path[id_param] = object_id(ctx, obj, i, owned=owned)
        else:
            path[name_param] = name
    return key, {**path, **(extra or {})}


def by_names(method: str, obj: Obj, suffix: str = "") -> tuple[str, dict[str, str]]:
    """The all-by-name route of `obj` (reads that learn ids, readiness reads)."""
    chain = obj.chain()
    layout = tuple(seg for seg, _ in chain)
    template = _template(layout, ("name",) * len(layout), suffix)
    key = _routes().get((method, template))
    if key is None:
        raise ToolError(f"No dimension route {method} {template} (specs/).")
    return key, {SEGMENTS[seg][1]: name for seg, name in chain}


def _sub(obj: Obj, depth: int) -> Obj:
    """The object at position `depth` of obj's chain, with its own parents (a node keeps its level if it has one)."""
    seg = obj.chain()[depth][0]
    if seg == "dimension":
        return Obj(obj.dimension)
    if seg == "level":
        return Obj(obj.dimension, obj.level)
    if seg == "node":
        return Obj(obj.dimension, obj.level, obj.node)
    return obj


def _ledger_id(ctx: ToolContext, seg: str, name: str, dim: str) -> str | None:
    ledger = ctx.session.ledger()
    current = lambda d: ledger.current("dimension", d or "")  # noqa: E731
    kind = {"dimension": "dimension", "level": "level", "definition": "attribute", "attribute": "attribute"}.get(seg)
    for rec in reversed(ledger.creates()):
        if rec.get("kind") != kind or rec.get("name") != name or not rec.get("id"):
            continue
        if kind == "dimension" or current((rec.get("parent") or {}).get("name")) == current(dim):
            return str(rec["id"])
    known = "attribute" if seg == "definition" else seg
    for rec in reversed(ledger.known_ids()):
        if rec.get("kind") == known and rec.get("name") == name and current(rec.get("dimension")) == current(dim):
            return str(rec["id"])
    return None


def object_id(ctx: ToolContext, obj: Obj, depth: int, *, owned: bool = True) -> str:
    """The id of the object at `depth` of obj's chain: from the ledger, else read once by its exact name (HIGHEST) and
    kept in the ledger. owned=True (write tools): the dimension must be this session's (the caller checks it)."""
    seg, name = obj.chain()[depth]
    found = _ledger_id(ctx, seg, name, obj.dimension)
    if found:
        return found
    target = _sub(obj, depth)
    key, path = by_names("GET", target)
    out = ctx.call(key, path=path, headers=HIGHEST, expect=(200,), retry_on=(404,), attempts=5, delay_s=2,
                   label=f"id of {seg} {target.shown()}")
    if not out.dry and not out.ok:
        raise ToolError(f"{ctx.spec.name}: cannot address {seg} {target.shown()} by id: its read by name answered "
                        f"{out.status}.")
    value = ctx.capture(out, "id", f"{seg}_{name}_id")
    if ctx.live and value:
        ctx.session.append({"type": "id", "kind": "attribute" if seg == "definition" else seg, "name": name,
                            "dimension": obj.dimension, "level": obj.level if seg in ("node", "level") else None,
                            "id": value, "owned": owned, "tool": ctx.spec.name, "invocation": ctx.invocation,
                            "planned": False})
    return str(value)


def ids_of(data: Any) -> dict[str, str]:
    """{name: id} of a list answer (levels, nodes, attribute definitions)."""
    items = data if isinstance(data, list) else (data or {}).get("content") or (data or {}).get("nodes") or [] \
        if isinstance(data, dict) else []
    return {str(i.get("name")): str(i.get("id")) for i in items if isinstance(i, dict) and i.get("name") is not None}
