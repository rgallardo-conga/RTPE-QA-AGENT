"""Dimension metadata tools: labels, versions (EC accounts only), level dataset mappings, node ancestors and the
dimension rename, on objects this session created.

Routes and payloads are the ones the lifecycle recipes verified live in qa2 (catalog/lifecycles.yaml dimension-structure,
dimension-nodes, dimension-attributes, dimension-datasets and dimension-index). Reads after a write use
pros-dimension-consistency: HIGHEST. Known service behavior (catalog/verified-behavior.yaml) is reported, never hidden:
label deletes answer 500 (dimension-delete-label-500) and an old name stays reserved for a few seconds after a rename
(dimension-rename-old-name-reserved).
"""

from __future__ import annotations

from typing import Any

from .common import HIGHEST, must
from .core import Param, ToolContext, ToolError, ToolSpec
from .dim_routes import ADDRESS, BY, Obj, by_names, resolve, variants
from .dimension import D, DDEF, DIM, DL, DLN, DN, ID_READS, NODE_READS, TIMEOUT, _ops, _own_nodes, own_child

LABEL_TARGETS = ("dimension", "level", "node", "attribute")
LABEL_LAYOUTS = (D, DL, DLN, DN, DDEF)  # dimension, level, node (level route), node (dimension route), attribute definition
LABEL_FINDING = "dimension-delete-label-500"
STALE_FINDING = "dimension-label-delete-stale-reads"
CONFIRM_READS = 3  # reads after the label first reads as gone (2 s apart): deleted labels come back in some reads


def _label_target(ctx: ToolContext) -> tuple[str, Obj, str]:
    """(target kind, the object on its path, the label's ledger key prefix) after checking the object is this session's.
    A label is the same object through every route (by name or id, a node through its level or the dimension): its
    ledger key names the dimension, the kind and the object."""
    p = ctx.params
    target, dim = p["target"], p["dimension"]
    ctx.require("dimension", dim)
    if target == "dimension":
        return target, Obj(dim), dim
    if target == "level":
        level = p["level"] or _missing(ctx, "level")
        own_child(ctx, "level", level, dim)
        return target, Obj(dim, level), f"{dim}/level:{level}"
    if target == "node":
        node = p["node"] or _missing(ctx, "node")
        _own_nodes(ctx, dim, [node])
        return target, Obj(dim, p["level"], node), f"{dim}/node:{node}"
    attribute = p["attribute"] or _missing(ctx, "attribute")
    own_child(ctx, "attribute", attribute, dim)
    return target, Obj(dim, attribute=attribute), f"{dim}/attribute:{attribute}"


def _missing(ctx: ToolContext, name: str) -> str:
    raise ToolError(f"{ctx.spec.name}: target {ctx.params['target']} needs {name}.")


def labels_of(data: Any) -> dict[str, str]:
    """{locale: value} of an object read with allLocales=true (labels[] of {locale, value})."""
    out: dict[str, str] = {}
    for item in (data or {}).get("labels") or [] if isinstance(data, dict) else []:
        if isinstance(item, dict) and item.get("locale") is not None:
            out[str(item["locale"])] = str(item.get("value"))
    return out


def _set_labels(ctx: ToolContext) -> None:
    p = ctx.params
    target, obj, shown = _label_target(ctx)
    labels = {str(k): str(v) for k, v in (p["labels"] or {}).items()}
    if not labels:
        raise ToolError("set_labels: labels {locale: value} is empty.")
    set_op, path = resolve(ctx, "POST", obj, "/labels")
    read_op, read_path = resolve(ctx, "GET", obj)
    out = must(ctx, ctx.call(set_op, path=path, body=[{"locale": k, "value": v} for k, v in labels.items()], expect=(204,),
                             retry_on=(404,), attempts=5, delay_s=2), f"set labels of {target} {obj.shown()}")
    for locale in labels:  # one ledger entry per label: delete_label deletes only labels this session set, each once
        ctx.created("label", f"{shown}#{locale}", out, parent={"kind": "dimension", "name": p["dimension"]})
    ctx.poll("dimension", read_op, path=read_path, query={"allLocales": "true"}, headers=HIGHEST, timeout_s=p["timeout_s"],
             label=f"labels of {obj.shown()}",
             until=lambda o: o.status == 200 and all(labels_of(o.data).get(k) == v for k, v in labels.items()))
    ctx.output("target", target)
    ctx.output("labels", labels)


def _delete_label(ctx: ToolContext) -> None:
    """DELETE one locale's label, sent once. A 500 is the known finding dimension-delete-label-500: recorded as known,
    reported with its error id, and the label is read back to say whether it stayed."""
    p = ctx.params
    target, obj, shown = _label_target(ctx)
    locale = p["locale"]
    key = f"{shown}#{locale}"
    ctx.require("label", key, delete=True)
    delete_op, path = resolve(ctx, "DELETE", obj, "/labels/{language}", extra={"language": locale})
    read_op, read_path = resolve(ctx, "GET", obj)
    shown = obj.shown()
    out = ctx.call(delete_op, path=path, expect=(204,), once=True, known=LABEL_FINDING, label=f"delete label {locale}")
    path = read_path
    if out.dry:
        ctx.poll("dimension", read_op, path=path, query={"allLocales": "true"}, headers=HIGHEST, timeout_s=p["timeout_s"],
                 label=f"label {locale} gone")
        ctx.deleted("label", key, out, gone=None, parent={"kind": "dimension", "name": p["dimension"]})
        return
    ctx.output("delete_status", out.status)
    if out.ok:
        gone = ctx.poll("dimension", read_op, path=path, query={"allLocales": "true"}, headers=HIGHEST, timeout_s=p["timeout_s"],
                        label=f"label {locale} gone", until=lambda o: o.status == 200 and locale not in labels_of(o.data))
        stale = _stale_reads(ctx, read_op, path, locale) if gone and gone.ok else 0
        if stale:
            ctx.output("stale_reads", stale)
            ctx.note(f"KNOWN {STALE_FINDING}: after reading as gone, the {locale} label was read again in {stale} of "
                     f"{CONFIRM_READS} later reads at HIGHEST (catalog/verified-behavior.yaml); reported, not hidden.")
            ctx.check(f"delete_label:{locale}", True, f"{shown}: DELETE 204; KNOWN {STALE_FINDING}: label {locale} read "
                      f"again in {stale}/{CONFIRM_READS} later reads")
        else:
            ctx.check(f"delete_label:{locale}", bool(gone and gone.ok), f"{shown}: DELETE 204, label {locale} gone"
                      + (f" and still gone in {CONFIRM_READS} later reads" if gone and gone.ok else ""))
        ctx.deleted("label", key, out, gone=bool(gone and gone.ok), parent={"kind": "dimension", "name": p["dimension"]})
        return
    if out.status is not None and out.status >= 500:
        after = ctx.call(read_op, path=path, query={"allLocales": "true"}, headers=HIGHEST, expect=(200,), label="label after 500")
        stayed = locale in labels_of(after.data) if after.ok else None
        ctx.output("finding", LABEL_FINDING)
        ctx.output("error_id", out.error_id)
        ctx.output("label_stayed", stayed)
        ctx.note(f"KNOWN {LABEL_FINDING}: DELETE {locale} answered {out.status} (error id {out.error_id}); the label "
                 + ("stays" if stayed else "is gone" if stayed is False else "could not be read back")
                 + ". Reported, not worked around (catalog/verified-behavior.yaml); it goes with its dimension.")
        ctx.check(f"delete_label:{locale}", True, f"KNOWN {LABEL_FINDING}: {out.status}, error id {out.error_id}, "
                  + ("label stays" if stayed else "label gone" if stayed is False else "read back failed"))
        ctx.deleted("label", key, out, gone=stayed is False, parent={"kind": "dimension", "name": p["dimension"]})
        return
    ctx.check(f"delete_label:{locale}", False, f"{shown}: DELETE answered {out.status} | {out.body[:200]}")
    ctx.deleted("label", key, out, gone=False, parent={"kind": "dimension", "name": p["dimension"]})


def _stale_reads(ctx: ToolContext, read_op: str, path: dict[str, str], locale: str) -> int:
    """How many of CONFIRM_READS later reads still show a label that already read as gone (verified-behavior
    dimension-label-delete-stale-reads: reads at HIGHEST alternate with stale label sets for minutes)."""
    stale = 0
    for i in range(CONFIRM_READS):
        ctx.sleep(2.0)
        again = ctx.call(read_op, path=path, query={"allLocales": "true"}, headers=HIGHEST, expect=(200,),
                         label=f"label {locale} still gone ({i + 1}/{CONFIRM_READS})")
        if again.ok and locale in labels_of(again.data):
            stale += 1
    return stale


def _version_ids(data: Any) -> list[str]:
    items = data if isinstance(data, list) else (data or {}).get("versions") or [] if isinstance(data, dict) else []
    return [str(v.get("version") or v.get("id")) if isinstance(v, dict) else str(v) for v in items]


def _create_dimension_version(ctx: ToolContext) -> None:
    """EC only: a new version of a dimension of this session (201 with the bare version id, qa2 2026-11-28); listed by
    GET .../versions. The version goes with its dimension."""
    p = ctx.params
    dim = p["dimension"]
    ctx.require("dimension", dim)
    key, path = resolve(ctx, "POST", Obj(dim), "/versions")
    out = must(ctx, ctx.call(key, path=path, expect=(200, 201)), "create version")
    if out.dry:
        version = ctx.capture(out, "$", "version_id")
    else:  # the bare version id: a JSON string or plain text (qa2 2026-11-28)
        data = out.data if out.data is not None else out.body
        version = (str(data).strip().strip('"') if isinstance(data, (str, int))
                   else str((data or {}).get("version") or (data or {}).get("id") or "") if isinstance(data, dict) else "")
        if not version:
            ctx.fail(f"create version answered {out.status} without a version id")
    ctx.created("dimension_version", version, out, parent={"kind": "dimension", "name": dim})
    ctx.output("dimension", dim)
    ctx.output("version", version)
    list_key, list_path = resolve(ctx, "GET", Obj(dim), "/versions")
    listed = ctx.poll("dimension", list_key, path=list_path, timeout_s=p["timeout_s"],
                      label="versions", soft=True, until=lambda o: o.status == 200 and version in _version_ids(o.data))
    if listed is not None and not listed.dry:
        ctx.output("versions", _version_ids(listed.data)[:20])


def _activate_dimension_version(ctx: ToolContext) -> None:
    """EC only. After an activation the dimension's hierarchies answer 404 on their parent route and outlive the dimension
    (verified-behavior dimension-hierarchy-outlives-dimension): refused while the session holds a hierarchy of it."""
    p = ctx.params
    dim, version = p["dimension"], p["version"]
    ctx.require("dimension", dim)
    ctx.require("dimension_version", version)
    ledger = ctx.session.ledger()
    deleted = {(r["kind"], r["name"]) for r in ledger.deletes()}
    open_hierarchies = [r["name"] for r in ledger.creates() if r.get("kind") == "hierarchy"
                        and (r.get("parent") or {}).get("name") == dim and ("hierarchy", r["name"]) not in deleted]
    if open_hierarchies:
        raise ToolError(f"activate_dimension_version: delete the hierarchies of {dim} first ({', '.join(open_hierarchies)}): after "
                        "an activation they answer 404 on their parent route and outlive the dimension "
                        "(verified-behavior dimension-hierarchy-outlives-dimension).")
    key, path = resolve(ctx, "POST", Obj(dim), "/versions/id/{versionID}/activate", extra={"versionID": version})
    must(ctx, ctx.call(key, path=path, expect=(200, 204)), "activate version")
    ctx.output("active", version)
    read, read_path = by_names("GET", Obj(dim))
    ctx.poll("dimension", read, path=read_path, headers=HIGHEST, timeout_s=p["timeout_s"],
             label="active version", until=lambda o: o.status == 200 and str((o.data or {}).get("activeVersion") or version) == version)


def _delete_dimension_version(ctx: ToolContext) -> None:
    p = ctx.params
    dim, version = p["dimension"], p["version"]
    ctx.require("dimension", dim)
    ctx.require("dimension_version", version, delete=True)
    key, path = resolve(ctx, "DELETE", Obj(dim), "/versions/id/{versionID}", extra={"versionID": version})
    out = ctx.call(key, path=path, expect=(204,), once=True)
    if not out.dry:
        ctx.check("delete_version", out.ok, f"DELETE version answered {out.status}" + (f" | {out.body[:200]}" if not out.ok else ""))
    list_key, list_path = resolve(ctx, "GET", Obj(dim), "/versions")
    gone = ctx.poll("dimension", list_key, path=list_path, timeout_s=p["timeout_s"],
                    label="version gone", soft=True, until=lambda o: o.status == 200 and version not in _version_ids(o.data))
    ctx.deleted("dimension_version", version, out, gone=None if not ctx.live else bool(out.ok and gone and gone.ok),
                parent={"kind": "dimension", "name": dim})


def _map_level_dataset(ctx: ToolContext) -> None:
    """Map a level of a dimension of this session to data-platform dataset columns (privileged: an account without the
    privilege gets 403). The mapping names a run-tagged dataset; no data-platform dataset is read or changed."""
    p = ctx.params
    dim, level, dataset = p["dimension"], p["level"], p["dataset"]
    ctx.require("dimension", dim)
    own_child(ctx, "level", level, dim)
    if ctx.tag not in dataset:
        raise ToolError(f"map_level_dataset: the dataset name {dataset!r} must carry the session's run tag {ctx.tag}.")
    key, path = resolve(ctx, "PUT", Obj(dim, level), "/dataset")
    body = {"nodeDataset": {"datasetName": dataset, "columnName": p["node_column"]},
            "labelDataset": {"datasetName": dataset, "columnName": p["label_column"]}}
    out = must(ctx, ctx.call(key, path=path, body=body, expect=(204,), retry_on=(404,), attempts=5, delay_s=2), "map level dataset")
    ctx.created("level_dataset", f"{dim}/{level}", out, parent={"kind": "dimension", "name": dim})
    read, read_path = resolve(ctx, "GET", Obj(dim, level), "/dataset")
    ctx.poll("dimension", read, path=read_path, headers=HIGHEST, timeout_s=p["timeout_s"], label="mapping",
             until=lambda o: o.status == 200 and ((o.data or {}).get("nodeDataset") or {}).get("columnName") == p["node_column"])
    every_key, every_path = resolve(ctx, "GET", Obj(dim), "/dataset")
    every = must(ctx, ctx.call(every_key, path=every_path, headers=HIGHEST, expect=(200,)), "read the dimension's mappings")
    if not every.dry:
        ctx.output("mappings", len(every.data) if isinstance(every.data, list) else every.data)
    ctx.output("mapping", body)


def _unmap_level_dataset(ctx: ToolContext) -> None:
    p = ctx.params
    dim, level = p["dimension"], p["level"]
    ctx.require("level_dataset", f"{dim}/{level}", delete=True)
    key, path = resolve(ctx, "DELETE", Obj(dim, level), "/dataset")
    out = ctx.call(key, path=path, expect=(204,), once=True)
    if not out.dry:
        ctx.check("unmap", out.ok, f"DELETE mapping answered {out.status}")
    # unmapped: the GET answers 200 without nodeDataset (verified-behavior dimension-datasets-omit-unmapped)
    read, path = resolve(ctx, "GET", Obj(dim, level), "/dataset")
    gone = ctx.poll("dimension", read, path=path, headers=HIGHEST, timeout_s=p["timeout_s"],
                    label="mapping gone", soft=True, until=lambda o: o.status in (200, 404) and not (o.data or {}).get("nodeDataset"))
    ctx.deleted("level_dataset", f"{dim}/{level}", out, gone=None if not ctx.live else bool(out.ok and gone and gone.ok),
                parent={"kind": "dimension", "name": dim})


def _ancestor_names(data: Any) -> set[tuple[str, str]]:
    return {(str(a.get("aspectName")), str(a.get("nodeName"))) for a in (data or {}).get("ancestors") or []
            if isinstance(a, dict)} if isinstance(data, dict) else set()


def _ancestor_ids(data: Any) -> set[str]:
    """Node reads list ancestors by id ({aspectID, nodeID}, qa2 2026-11-30)."""
    return {str(a.get("nodeID") or a.get("nodeId")) for a in (data or {}).get("ancestors") or []
            if isinstance(a, dict)} if isinstance(data, dict) else set()


def _move_node(ctx: ToolContext) -> None:
    """Give a node of this session another parent (a node of this session on the upper level) and read until the node
    lists it as its ancestor (node reads list ancestors by id). Without level: the dimension-level route."""
    p = ctx.params
    dim, level, node, parent_level, parent = p["dimension"], p["level"], p["node"], p["parent_level"], p["parent"]
    _own_nodes(ctx, dim, [node, parent])
    found = must(ctx, ctx.call("dimension.getNodeMetadata_9", path={"dimName": dim, "aspectName": parent_level, "nodeName": parent},
                               headers=HIGHEST, expect=(200,), label=f"new parent {parent}"), "read the new parent")
    parent_id = None if found.dry else str((found.data or {}).get("id"))
    body = {"nodeName": parent, "aspectName": parent_level}
    key, path = resolve(ctx, "POST", Obj(dim, level, node), "/ancestor")
    must(ctx, ctx.call(key, path=path, body=body, expect=(204,)), "move node")
    read, path = resolve(ctx, "GET", Obj(dim, level, node))
    ctx.poll("dimension", read, path=path, headers=HIGHEST, timeout_s=p["timeout_s"], label=f"{node} under {parent}",
             until=lambda o: o.status == 200 and (parent_id in _ancestor_ids(o.data)
                                                  or (parent_level, parent) in _ancestor_names(o.data)))
    ctx.output("moved", {node: f"{parent_level}/{parent}"})


def _rename_dimension(ctx: ToolContext) -> None:
    """Rename a dimension of this session (text body). The new name keeps the run tag; renaming back to a name used a
    moment ago answers 409 DIM-001012 for a few seconds (dimension-rename-old-name-reserved): a rejected rename changed
    nothing, so it is sent again. The ledger follows the rename: later tools and the cleanup use the new name."""
    p = ctx.params
    old, new = p["dimension"], p["new_name"]
    found = ctx.require("dimension", old)
    if new == old:
        raise ToolError("rename_dimension: the new name is the current one.")
    ctx.claim(new)
    key, path = resolve(ctx, "PUT", Obj(old), "/name")
    must(ctx, ctx.call(key, path=path, body=new, expect=(204,), retry_on=(409,), attempts=p["attempts"], delay_s=3),
         f"rename {old} -> {new}")
    ctx.session.append({"type": "rename", "kind": "dimension", "name": old, "new": new, "tool": ctx.spec.name,
                        "invocation": ctx.invocation, "planned": not ctx.live})
    ctx.output("renamed", {old: new})
    dim_id = found.get("id")
    ctx.poll("dimension", "dimension.getDimensionMetadata_1", path={"dimName": new}, headers=HIGHEST, timeout_s=p["timeout_s"],
             label=f"renamed {new}", until=lambda o: o.status == 200 and (not dim_id or (o.data or {}).get("id") == dim_id))


TARGET = Param("target", "string", "object whose labels change: dimension, level, node or attribute (all this session's)",
               "dimension", enum=LABEL_TARGETS)
LEVEL = Param("level", "string", "level (aspect) name; a node without it uses the dimension-level node routes", None)
NODE = Param("node", "string", "node name (target node)", None)
ATTRIBUTE = Param("attribute", "string", "node attribute name (target attribute)", None)
VERSION = Param("version", "string", "version id (ledger: create_dimension_version)")
LABEL_SET_OPS = _ops(*(variants("POST", layout, "/labels") for layout in LABEL_LAYOUTS),
                     *(variants("GET", layout) for layout in LABEL_LAYOUTS), ID_READS)
LABEL_DELETE_OPS = _ops(*(variants("DELETE", layout, "/labels/{language}") for layout in LABEL_LAYOUTS),
                        *(variants("GET", layout) for layout in LABEL_LAYOUTS), ID_READS)

TOOLS = [
    ToolSpec("set_labels", "dimension", "Set labels (one per locale) of a dimension, level, node (level or dimension-level "
             "route) or attribute definition this session created, by name or id, and read them back with allLocales.",
             "write-own", (TARGET, DIM, LEVEL, NODE, ATTRIBUTE,
                           Param("labels", "object", "{locale: value}", {"en": "${tag} en", "es": "${tag} es"}), BY, ADDRESS,
                           TIMEOUT),
             _set_labels, requires=("dimension",), produces=("label",), cleanup="delete_dimension",
             operations=LABEL_SET_OPS, types=("e2e", "functional")),
    ToolSpec("delete_label", "dimension", "Delete one locale's label of a dimension, level, node or attribute of this "
             "session (sent once; by name or id); a 500 is the known finding dimension-delete-label-500, reported with its "
             "error id; three confirming reads report a deleted label read again (dimension-label-delete-stale-reads).",
             "write-own", (TARGET, DIM, LEVEL, NODE, ATTRIBUTE, Param("locale", "string", "locale of the label", "es"), BY,
                           ADDRESS, TIMEOUT),
             _delete_label, requires=("label",), operations=LABEL_DELETE_OPS, types=("e2e", "functional"),
             notes="verified-behavior dimension-delete-label-500 (a 500, reported with its error id) and "
                   "dimension-label-delete-stale-reads (a deleted label read again: 3 confirming reads, 2 s apart)"),
    ToolSpec("create_dimension_version", "dimension", "EC accounts only: create a version of a dimension of this session "
             "(bare version id; by name or id) and read the version list; the version goes with its dimension.",
             "write-own", (DIM, BY, ADDRESS, TIMEOUT), _create_dimension_version, requires=("dimension",),
             produces=("dimension_version",), cleanup="delete_dimension", ec_only=True,
             operations=_ops(variants("POST", D, "/versions"), variants("GET", D, "/versions")), types=("e2e", "functional")),
    ToolSpec("activate_dimension_version", "dimension", "EC accounts only: activate a version this session created (by name "
             "or id); refused while the session holds a hierarchy of the dimension (it would outlive the dimension).",
             "write-own", (DIM, VERSION, BY, ADDRESS, TIMEOUT), _activate_dimension_version, requires=("dimension_version",),
             ec_only=True, operations=_ops(variants("POST", D, "/versions/id/{versionID}/activate"),
                                           ("dimension.getDimensionMetadata_1",)), types=("e2e", "functional")),
    ToolSpec("delete_dimension_version", "dimension", "EC accounts only: delete a version this session created (sent once; "
             "by name or id) and read the version list until it is gone.",
             "write-own", (DIM, VERSION, BY, ADDRESS, TIMEOUT), _delete_dimension_version, requires=("dimension_version",),
             ec_only=True, operations=_ops(variants("DELETE", D, "/versions/id/{versionID}"), variants("GET", D, "/versions")),
             types=("e2e", "functional")),
    ToolSpec("map_level_dataset", "dimension", "Map a level of a dimension of this session to run-tagged data-platform "
             "dataset columns (privileged; by name or id) and read the mapping back.",
             "write-own", (DIM, Param("level", "string", "level (aspect) name"),
                           Param("dataset", "string", "dataset name (must carry the run tag)", "${tag}_DS"),
                           Param("node_column", "string", "column of the node names", "NODE"),
                           Param("label_column", "string", "column of the labels", "LABEL"), BY, ADDRESS, TIMEOUT),
             _map_level_dataset, requires=("dimension", "level"), produces=("level_dataset",), cleanup="delete_dimension",
             operations=_ops(variants("PUT", DL, "/dataset"), variants("GET", DL, "/dataset"), variants("GET", D, "/dataset"),
                             ID_READS), types=("e2e", "functional")),
    ToolSpec("unmap_level_dataset", "dimension", "Delete a level dataset mapping this session made (sent once; by name or "
             "id) and read until the level has none.",
             "write-own", (DIM, Param("level", "string", "level (aspect) name"), BY, ADDRESS, TIMEOUT), _unmap_level_dataset,
             requires=("level_dataset",), operations=_ops(variants("DELETE", DL, "/dataset"), variants("GET", DL, "/dataset"),
                                                          ID_READS), types=("e2e", "functional")),
    ToolSpec("move_node", "dimension", "Give a node this session added another parent (a node of this session on the upper "
             "level; level or dimension-level route; by name or id) and read until its ancestors show it.",
             "write-own", (DIM, Param("level", "string", "level of the node (None: the dimension-level route)", None),
                           Param("node", "string", "node to move (this session's)"),
                           Param("parent_level", "string", "upper level of the new parent"),
                           Param("parent", "string", "new parent node (this session's)"), BY, ADDRESS, TIMEOUT),
             _move_node, requires=("nodes",),
             operations=_ops(variants("POST", DLN, "/ancestor"), variants("POST", DN, "/ancestor"), variants("GET", DLN),
                             variants("GET", DN), ID_READS), types=("e2e", "functional")),
    ToolSpec("rename_dimension", "dimension", "Rename a dimension this session created (by name or id); the new name keeps "
             "the run tag. A 409 right after an earlier rename (old name reserved) is sent again; the ledger follows the new "
             "name.",
             "write-own", (DIM, Param("new_name", "string", "new name (must carry the run tag)", "${tag}_DR"),
                           Param("attempts", "integer", "sends while the name is reserved (409)", 10, minimum=1, maximum=20),
                           BY, ADDRESS, TIMEOUT),
             _rename_dimension, requires=("dimension",),
             operations=_ops(variants("PUT", D, "/name"), ("dimension.getDimensionMetadata_1",)), types=("e2e", "functional"),
             notes="verified-behavior dimension-rename-old-name-reserved"),
]