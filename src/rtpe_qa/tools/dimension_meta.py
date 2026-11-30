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
from .dimension import DIM, TIMEOUT, _own_nodes

# label target -> (set labels, delete one label, read back)
LABEL_OPS = {
    "dimension": ("dimension.updateDimensionLabels_1", "dimension.deleteNodeLabel_17", "dimension.getDimensionMetadata_1"),
    "level": ("dimension.updateAspectLabels_3", "dimension.deleteNodeLabel_12", "dimension.getAspectMetadata_3"),
    "node": ("dimension.updateNodeLabels_11", "dimension.deleteNodeLabel_14", "dimension.getNodeMetadata_9"),
    "attribute": ("dimension.updateNodeLabels_13", "dimension.deleteNodeLabels_3", "dimension.getAttributeDefinitionMetadata_3"),
}
# by=id: the dimension's own label routes addressed by its id (the id its create returned, from the ledger)
LABEL_OPS_BY_ID = {
    "dimension": ("dimension.updateDimensionLabels", "dimension.deleteNodeLabel_8", "dimension.getDimensionMetadata"),
}
LABEL_FINDING = "dimension-delete-label-500"
STALE_FINDING = "dimension-label-delete-stale-reads"
CONFIRM_READS = 3  # reads after the label first reads as gone (2 s apart): deleted labels come back in some reads


def _label_target(ctx: ToolContext) -> tuple[str, dict[str, str], str, tuple[str, str, str]]:
    """(target kind, path of the object, its display name, its label operations) after checking the object is this
    session's. A label is the same object through either route: its ledger key is the dimension's name."""
    p = ctx.params
    target, dim = p["target"], p["dimension"]
    found = ctx.require("dimension", dim)
    if p.get("by") == "id":
        if target not in LABEL_OPS_BY_ID:
            raise ToolError(f"{ctx.spec.name}: by=id addresses the dimension's own labels only (target dimension).")
        if not found.get("id"):
            raise ToolError(f"{ctx.spec.name}: the ledger holds no id for dimension {dim!r} (its create answered none): use by=name.")
        return target, {"dimID": str(found["id"])}, dim, LABEL_OPS_BY_ID[target]
    return (*_label_path(ctx, target, dim), LABEL_OPS[target])


def _label_path(ctx: ToolContext, target: str, dim: str) -> tuple[str, dict[str, str], str]:
    p = ctx.params
    if target == "dimension":
        return target, {"dimName": dim}, dim
    if target == "level":
        level = p["level"] or _missing(ctx, "level")
        return target, {"dimName": dim, "aspectName": level}, f"{dim}/{level}"
    if target == "node":
        level, node = p["level"] or _missing(ctx, "level"), p["node"] or _missing(ctx, "node")
        _own_nodes(ctx, dim, [node])
        return target, {"dimName": dim, "aspectName": level, "nodeName": node}, f"{dim}/{level}/{node}"
    attribute = p["attribute"] or _missing(ctx, "attribute")
    ledger = ctx.session.ledger()
    if not any(r.get("kind") == "attribute" and r.get("name") == attribute and (r.get("parent") or {}).get("name") == dim
               for r in ledger.creates()):
        raise ToolError(f"{ctx.spec.name}: attribute {attribute!r} of {dim} is not in the ledger of session {ctx.tag}.")
    return target, {"dimName": dim, "attributeName": attribute}, f"{dim}/{attribute}"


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
    target, path, shown, (set_op, _, read_op) = _label_target(ctx)
    labels = {str(k): str(v) for k, v in (p["labels"] or {}).items()}
    if not labels:
        raise ToolError("set_labels: labels {locale: value} is empty.")
    out = must(ctx, ctx.call(set_op, path=path, body=[{"locale": k, "value": v} for k, v in labels.items()], expect=(204,),
                             retry_on=(404,), attempts=5, delay_s=2), f"set labels of {target} {shown}")
    for locale in labels:  # one ledger entry per label: delete_label deletes only labels this session set, each once
        ctx.created("label", f"{shown}#{locale}", out, parent={"kind": "dimension", "name": p["dimension"]})
    ctx.poll("dimension", read_op, path=path, query={"allLocales": "true"}, headers=HIGHEST, timeout_s=p["timeout_s"],
             label=f"labels of {shown}", until=lambda o: o.status == 200 and all(labels_of(o.data).get(k) == v for k, v in labels.items()))
    ctx.output("target", target)
    ctx.output("labels", labels)


def _delete_label(ctx: ToolContext) -> None:
    """DELETE one locale's label, sent once. A 500 is the known finding dimension-delete-label-500: recorded as known,
    reported with its error id, and the label is read back to say whether it stayed."""
    p = ctx.params
    target, path, shown, (_, delete_op, read_op) = _label_target(ctx)
    locale = p["locale"]
    key = f"{shown}#{locale}"
    ctx.require("label", key, delete=True)
    out = ctx.call(delete_op, path={**path, "language": locale}, expect=(204,), once=True, known=LABEL_FINDING,
                   label=f"delete label {locale}")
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
    out = must(ctx, ctx.call("dimension.createVersion_1", path={"dimName": dim}, expect=(200, 201)), "create version")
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
    listed = ctx.poll("dimension", "dimension.getAllVersions_1", path={"dimName": dim}, timeout_s=p["timeout_s"],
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
    must(ctx, ctx.call("dimension.activateVersion_1", path={"dimName": dim, "versionID": version}, expect=(200, 204)),
         "activate version")
    ctx.output("active", version)
    ctx.poll("dimension", "dimension.getDimensionMetadata_1", path={"dimName": dim}, headers=HIGHEST, timeout_s=p["timeout_s"],
             label="active version", until=lambda o: o.status == 200 and str((o.data or {}).get("activeVersion") or version) == version)


def _delete_dimension_version(ctx: ToolContext) -> None:
    p = ctx.params
    dim, version = p["dimension"], p["version"]
    ctx.require("dimension", dim)
    ctx.require("dimension_version", version, delete=True)
    out = ctx.call("dimension.deleteDimensionVersion_1", path={"dimName": dim, "versionID": version}, expect=(204,), once=True)
    if not out.dry:
        ctx.check("delete_version", out.ok, f"DELETE version answered {out.status}" + (f" | {out.body[:200]}" if not out.ok else ""))
    gone = ctx.poll("dimension", "dimension.getAllVersions_1", path={"dimName": dim}, timeout_s=p["timeout_s"],
                    label="version gone", soft=True, until=lambda o: o.status == 200 and version not in _version_ids(o.data))
    ctx.deleted("dimension_version", version, out, gone=None if not ctx.live else bool(out.ok and gone and gone.ok),
                parent={"kind": "dimension", "name": dim})


def _map_level_dataset(ctx: ToolContext) -> None:
    """Map a level of a dimension of this session to data-platform dataset columns (privileged: an account without the
    privilege gets 403). The mapping names a run-tagged dataset; no data-platform dataset is read or changed."""
    p = ctx.params
    dim, level, dataset = p["dimension"], p["level"], p["dataset"]
    ctx.require("dimension", dim)
    if ctx.tag not in dataset:
        raise ToolError(f"map_level_dataset: the dataset name {dataset!r} must carry the session's run tag {ctx.tag}.")
    path = {"dimName": dim, "aspectName": level}
    body = {"nodeDataset": {"datasetName": dataset, "columnName": p["node_column"]},
            "labelDataset": {"datasetName": dataset, "columnName": p["label_column"]}}
    out = must(ctx, ctx.call("dimension.upsertAspectDataset_3", path=path, body=body, expect=(204,), retry_on=(404,),
                             attempts=5, delay_s=2), "map level dataset")
    ctx.created("level_dataset", f"{dim}/{level}", out, parent={"kind": "dimension", "name": dim})
    ctx.poll("dimension", "dimension.getAspectDataset_3", path=path, headers=HIGHEST, timeout_s=p["timeout_s"], label="mapping",
             until=lambda o: o.status == 200 and ((o.data or {}).get("nodeDataset") or {}).get("columnName") == p["node_column"])
    every = must(ctx, ctx.call("dimension.getDimensionDatasets_1", path={"dimName": dim}, headers=HIGHEST, expect=(200,)),
                 "read the dimension's mappings")
    if not every.dry:
        ctx.output("mappings", len(every.data) if isinstance(every.data, list) else every.data)
    ctx.output("mapping", body)


def _unmap_level_dataset(ctx: ToolContext) -> None:
    p = ctx.params
    dim, level = p["dimension"], p["level"]
    ctx.require("level_dataset", f"{dim}/{level}", delete=True)
    path = {"dimName": dim, "aspectName": level}
    out = ctx.call("dimension.deleteAspectDataset_3", path=path, expect=(204,), once=True)
    if not out.dry:
        ctx.check("unmap", out.ok, f"DELETE mapping answered {out.status}")
    # unmapped: the GET answers 200 without nodeDataset (verified-behavior dimension-datasets-omit-unmapped)
    gone = ctx.poll("dimension", "dimension.getAspectDataset_3", path=path, headers=HIGHEST, timeout_s=p["timeout_s"],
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
    if level:
        must(ctx, ctx.call("dimension.updateNodeAncestor_9", path={"dimName": dim, "aspectName": level, "nodeName": node},
                           body=body, expect=(204,)), "move node")
        read, path = "dimension.getNodeMetadata_9", {"dimName": dim, "aspectName": level, "nodeName": node}
    else:
        must(ctx, ctx.call("dimension.updateNodeAncestor_11", path={"dimName": dim, "nodeName": node}, body=body, expect=(204,)),
             "move node")
        read, path = "dimension.getNodeMetadata_11", {"dimName": dim, "nodeName": node}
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
    must(ctx, ctx.call("dimension.renameDimension_1", path={"dimName": old}, body=new, expect=(204,), retry_on=(409,),
                       attempts=p["attempts"], delay_s=3), f"rename {old} -> {new}")
    ctx.session.append({"type": "rename", "kind": "dimension", "name": old, "new": new, "tool": ctx.spec.name,
                        "invocation": ctx.invocation, "planned": not ctx.live})
    ctx.output("renamed", {old: new})
    dim_id = found.get("id")
    ctx.poll("dimension", "dimension.getDimensionMetadata_1", path={"dimName": new}, headers=HIGHEST, timeout_s=p["timeout_s"],
             label=f"renamed {new}", until=lambda o: o.status == 200 and (not dim_id or (o.data or {}).get("id") == dim_id))


TARGET = Param("target", "string", "object whose labels change: dimension, level, node or attribute (all this session's)",
               "dimension", enum=tuple(LABEL_OPS))
LEVEL = Param("level", "string", "level (aspect) name", None)
NODE = Param("node", "string", "node name (target node)", None)
ATTRIBUTE = Param("attribute", "string", "node attribute name (target attribute)", None)
BY = Param("by", "string", "address the dimension by name or by id (the id its create returned; target dimension only)",
           "name", enum=("name", "id"))
VERSION = Param("version", "string", "version id (ledger: create_dimension_version)")
_ALL_LABEL_OPS = (*LABEL_OPS.values(), *LABEL_OPS_BY_ID.values())

TOOLS = [
    ToolSpec("set_labels", "dimension", "Set labels (one per locale) of a dimension, level, node or node attribute this "
             "session created, and read them back with allLocales.",
             "write-own", (TARGET, DIM, LEVEL, NODE, ATTRIBUTE,
                           Param("labels", "object", "{locale: value}", {"en": "${tag} en", "es": "${tag} es"}), BY, TIMEOUT),
             _set_labels, requires=("dimension",), produces=("label",), cleanup="delete_dimension",
             operations=tuple(op for ops in _ALL_LABEL_OPS for op in (ops[0], ops[2])), types=("e2e", "functional")),
    ToolSpec("delete_label", "dimension", "Delete one locale's label of a dimension, level, node or attribute of this "
             "session (sent once); a 500 is the known finding dimension-delete-label-500, reported with its error id; "
             "three confirming reads report a deleted label read again (dimension-label-delete-stale-reads).",
             "write-own", (TARGET, DIM, LEVEL, NODE, ATTRIBUTE, Param("locale", "string", "locale of the label", "es"), BY,
                           TIMEOUT),
             _delete_label, requires=("label",),
             operations=tuple(op for ops in _ALL_LABEL_OPS for op in (ops[1], ops[2])), types=("e2e", "functional"),
             notes="verified-behavior dimension-delete-label-500 (a 500, reported with its error id) and "
                   "dimension-label-delete-stale-reads (a deleted label read again: 3 confirming reads, 2 s apart)"),
    ToolSpec("create_dimension_version", "dimension", "EC accounts only: create a version of a dimension of this session "
             "(bare version id) and read the version list; the version goes with its dimension.",
             "write-own", (DIM, TIMEOUT), _create_dimension_version, requires=("dimension",), produces=("dimension_version",),
             cleanup="delete_dimension", ec_only=True,
             operations=("dimension.createVersion_1", "dimension.getAllVersions_1"), types=("e2e", "functional")),
    ToolSpec("activate_dimension_version", "dimension", "EC accounts only: activate a version this session created; refused "
             "while the session holds a hierarchy of the dimension (it would outlive the dimension).",
             "write-own", (DIM, VERSION, TIMEOUT), _activate_dimension_version, requires=("dimension_version",), ec_only=True,
             operations=("dimension.activateVersion_1", "dimension.getDimensionMetadata_1"), types=("e2e", "functional")),
    ToolSpec("delete_dimension_version", "dimension", "EC accounts only: delete a version this session created (sent once) "
             "and read the version list until it is gone.",
             "write-own", (DIM, VERSION, TIMEOUT), _delete_dimension_version, requires=("dimension_version",), ec_only=True,
             operations=("dimension.deleteDimensionVersion_1", "dimension.getAllVersions_1"), types=("e2e", "functional")),
    ToolSpec("map_level_dataset", "dimension", "Map a level of a dimension of this session to run-tagged data-platform "
             "dataset columns (privileged) and read the mapping back.",
             "write-own", (DIM, Param("level", "string", "level (aspect) name"),
                           Param("dataset", "string", "dataset name (must carry the run tag)", "${tag}_DS"),
                           Param("node_column", "string", "column of the node names", "NODE"),
                           Param("label_column", "string", "column of the labels", "LABEL"), TIMEOUT),
             _map_level_dataset, requires=("dimension", "level"), produces=("level_dataset",), cleanup="delete_dimension",
             operations=("dimension.upsertAspectDataset_3", "dimension.getAspectDataset_3", "dimension.getDimensionDatasets_1"),
             types=("e2e", "functional")),
    ToolSpec("unmap_level_dataset", "dimension", "Delete a level dataset mapping this session made (sent once) and read "
             "until the level has none.",
             "write-own", (DIM, Param("level", "string", "level (aspect) name"), TIMEOUT), _unmap_level_dataset,
             requires=("level_dataset",), operations=("dimension.deleteAspectDataset_3", "dimension.getAspectDataset_3"),
             types=("e2e", "functional")),
    ToolSpec("move_node", "dimension", "Give a node this session added another parent (a node of this session on the upper "
             "level) and read until its ancestors show it.",
             "write-own", (DIM, Param("level", "string", "level of the node (None: the dimension-level route)", None),
                           Param("node", "string", "node to move (this session's)"),
                           Param("parent_level", "string", "upper level of the new parent"),
                           Param("parent", "string", "new parent node (this session's)"), TIMEOUT),
             _move_node, requires=("nodes",),
             operations=("dimension.updateNodeAncestor_9", "dimension.updateNodeAncestor_11", "dimension.getNodeMetadata_9",
                         "dimension.getNodeMetadata_11"), types=("e2e", "functional")),
    ToolSpec("rename_dimension", "dimension", "Rename a dimension this session created; the new name keeps the run tag. A 409 "
             "right after an earlier rename (old name reserved) is sent again; the ledger follows the new name.",
             "write-own", (DIM, Param("new_name", "string", "new name (must carry the run tag)", "${tag}_DR"),
                           Param("attempts", "integer", "sends while the name is reserved (409)", 10, minimum=1, maximum=20),
                           TIMEOUT),
             _rename_dimension, requires=("dimension",),
             operations=("dimension.renameDimension_1", "dimension.getDimensionMetadata_1"), types=("e2e", "functional"),
             notes="verified-behavior dimension-rename-old-name-reserved"),
]
