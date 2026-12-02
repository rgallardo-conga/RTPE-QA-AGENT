"""Evaluation tools: a pricing method from element templates, its evaluation (v1/v2, batch, expected values), reads and
the delete.

A pricing method needs every object its formulas reference (lookup tables, dimensions); an evaluation needs the method
and keys that exist, and records when it asserts values. The target currency of an evaluation (`currency`) is converted
by the service with the tenant's conversions (query parameter cur).
"""

from __future__ import annotations

from typing import Any

from .common import chunks, dataset_value, must
from .core import Param, ToolContext, ToolError, ToolFailure, ToolSpec

LOOKUP_FORMULA = 'LOOKUP_RESULT(LOOKUP(SEARCH,"{table}",CURRDATE("CST")),DECIMAL_COLUMN,"{column}")'
BY = Param("by", "string", "address the method by its name or by its id (the id comes from the ledger, or is read once by "
           "the exact name)", "name", enum=("name", "id"))
SINGLE_MAX = 100  # mode single sends one request per key


def method_id(ctx: ToolContext, name: str, *, owned: bool) -> str:
    """The id of a pricing method: from the ledger when this session created it; otherwise (owned=False, reads) read once
    by its exact name. A dry run plans with a placeholder."""
    rec = ctx.session.ledger().find("pricing_method", name, target=ctx.client.target)
    if rec and rec.get("id"):
        return str(rec["id"])
    if owned:
        ctx.require("pricing_method", name)
        raise ToolError(f"{ctx.spec.name}: the ledger has no id for method {name} (its create answered without one).")
    if not ctx.live:
        return ctx.placeholder("method_id")
    out = must(ctx, ctx.call("evaluation.getByName", path={"method-name": name}, expect=(200,), label=f"id of {name}"),
               f"id of method {name}")
    found = (out.data.get("id") or out.data.get("methodId")) if isinstance(out.data, dict) else None
    if not found:
        raise ToolFailure(f"{ctx.spec.name}: GET /method/name/{name} answered without an id.")
    return str(found)


def method_ref(ctx: ToolContext, name: str) -> dict[str, str]:
    """Path of the /method/{method-reference-type}/{method-reference}/... routes, by name or by id (`by`)."""
    if ctx.params.get("by") == "id":
        return {"method-reference-type": "id", "method-reference": method_id(ctx, name, owned=False)}
    return {"method-reference-type": "name", "method-reference": name}


def element(spec: dict[str, Any], index: int) -> dict[str, Any]:
    """An element from a template:
    {kind: lookup, table, column=col1} | {kind: dim_value, dimension} | {kind: constant, value} |
    {kind: formula, formula, type=DECIMAL}; optional name (default Element<n>) and internal (false)."""
    kind = spec.get("kind", "formula")
    name = spec.get("name") or f"Element{index}"
    if kind == "lookup":
        if not spec.get("table"):
            raise ToolError("element lookup: needs table.")
        formula, typ = LOOKUP_FORMULA.format(table=spec["table"], column=spec.get("column", "col1")), "DECIMAL"
    elif kind == "dim_value":
        formula, typ = f'DIM_VALUE("{spec["dimension"]}")', "STRING"
    elif kind == "constant":
        formula, typ = str(spec["value"]), spec.get("type", "DECIMAL")
    elif kind == "formula":
        if not spec.get("formula"):
            raise ToolError("element formula: needs formula.")
        formula, typ = str(spec["formula"]), spec.get("type", "DECIMAL")
    else:
        raise ToolError(f"unknown element kind {kind!r} (lookup, dim_value, constant, formula).")
    return {"name": name, "type": typ, "internal": bool(spec.get("internal", False)), "formula": formula}


def _create_pricing_method(ctx: ToolContext) -> None:
    p = ctx.params
    name = p["name"]
    specs = p["elements"] or ([{"kind": "lookup", "table": t, "column": p["column"]} for t in p["lookups"]] if p["lookups"] else None)
    if not specs:
        raise ToolError("create_pricing_method: give elements (templates) or lookups (table names).")
    elements = [element(s, i) for i, s in enumerate(specs, start=1)]
    body = {"name": name, "effectiveStart": p["effective_start"], "effectiveEnd": p["effective_end"],
            "description": p["description"] or f"rtpe-qa tool session {ctx.tag}", "elements": elements}
    out = must(ctx, ctx.call("evaluation.add", body=body, expect=(201,)), "create pricing method")
    method_id = ctx.capture(out, ["id", "methodId"], "method_id", required=False)
    ctx.created("pricing_method", name, out, id=method_id, cleanup=("delete_pricing_method", {"name": name}),
                delete={"call": "evaluation.deleteByName", "path": {"method-name": name}})
    ctx.output("name", name)
    ctx.output("id", method_id)
    ctx.output("elements", [e["name"] for e in elements])
    ctx.poll("evaluation", "evaluation.getByName", path={"method-name": name}, timeout_s=p["timeout_s"])


def _item_values(data: Any, index: int) -> list[Any]:
    results = data.get("itemResults") if isinstance(data, dict) else None
    out = []
    for item in results if isinstance(results, list) else []:
        elements = item.get("elements") if isinstance(item, dict) else None
        try:
            out.append(elements[index].get("value") if elements else None)
        except (IndexError, AttributeError):
            out.append(None)
    return out


def _same(a: Any, b: Any, tolerance: float) -> bool:
    if str(a) == str(b):
        return True
    try:
        return abs(float(a) - float(b)) <= tolerance
    except (TypeError, ValueError):
        return False


def _single_value(data: Any, index: int) -> Any:
    elements = data.get("elements") if isinstance(data, dict) else None
    try:
        return elements[index].get("value") if elements else None
    except (IndexError, AttributeError):
        return None


def _key_segment(dimension: str, node: str, extra: list[dict[str, str]]) -> str:
    """The {key} segment of the single-item route: key;D=node;D2=node2 (dimension names)."""
    return "key;" + ";".join([f"{dimension}={node}"] + [f"{e['dimName']}={e['nodeName']}" for e in extra])


def _evaluate_price_items(ctx: ToolContext) -> None:
    p = ctx.params
    nodes = [str(n) for n in p["nodes"]]
    extra = [{"dimName": str(k["dimension"]), "nodeName": str(k["node"])} for k in p["extra_key"] or []]
    expected = [str(v) for v in p["expected"]] if p["expected"] else []
    mode = p["mode"]
    if expected and len(expected) != len(nodes):
        raise ToolError("evaluate_price_items: one expected value per node.")
    if mode != "values" and p["version"] == "v2":
        raise ToolError("evaluate_price_items: version v2 is the batch route (mode values).")
    if expected and mode in ("debug", "supporting_info"):
        raise ToolError("evaluate_price_items: expected values are checked in mode values or single.")
    if mode == "single" and len(nodes) > SINGLE_MAX:
        raise ToolError(f"evaluate_price_items: mode single sends one request per key: at most {SINGLE_MAX} nodes.")
    # without `on` the service evaluates at its own current date and time; a date alone means midnight, so a method
    # updated today would be evaluated with its previous version (verified-behavior evaluation-method-update-effective-now)
    query = {"on": p["on"]} if p["on"] else {}
    if p["currency"]:
        if p["version"] == "v2":
            raise ToolError("evaluate_price_items: the v2 batch takes no target currency (cur); use version v1.")
        if mode in ("debug", "supporting_info"):
            raise ToolError(f"evaluate_price_items: mode {mode} takes no target currency (cur).")
        query["cur"] = p["currency"]
    ref = method_ref(ctx, p["method"])
    ctx.output("method_reference", ref)
    if mode in ("debug", "supporting_info"):
        _evaluate_support(ctx, ref, nodes, extra, mode, query)
        return
    got: list[Any] = []
    if mode == "single":
        for node, want in zip(nodes, expected or [None] * len(nodes)):
            path = {**ref, "values": "values", "key": _key_segment(p["dimension"], node, extra)}
            if want is not None:
                out = ctx.poll("evaluation", "evaluation.getValue", path=path, query=query, timeout_s=p["timeout_s"],
                               label=f"value {node}", until=lambda o, w=want: o.status == 200 and _same(
                                   _single_value(o.data, p["element"]), w, p["tolerance"]))
            else:
                out = must(ctx, ctx.call("evaluation.getValue", path=path, query=query, expect=(200,), label=f"value {node}"),
                           f"value of {node}")
            if out is not None and not out.dry:
                got.append(_single_value(out.data, p["element"]))
    else:
        op = "evaluation.getValuesV2" if p["version"] == "v2" else "evaluation.getValues"
        path = {**ref, "values": "values"}
        for n, batch in enumerate(chunks(nodes, p["batch_size"]), start=1):
            body = {"batchItems": [{"key": [{"dimName": p["dimension"], "nodeName": node}] + extra} for node in batch]}
            want = expected[(n - 1) * p["batch_size"]:(n - 1) * p["batch_size"] + len(batch)]
            if want:  # evaluation sees lookup and dimension writes later: read until consistent, time it
                out = ctx.poll("evaluation", op, path=path, query=query, body=body, timeout_s=p["timeout_s"], label=f"batch {n}",
                               until=lambda o, w=want: o.status == 200 and all(
                                   _same(a, b, p["tolerance"]) for a, b in zip(_item_values(o.data, p["element"]), w)))
            else:
                out = must(ctx, ctx.call(op, path=path, query=query, body=body, expect=(200,), label=f"batch {n}"),
                           f"evaluate batch {n}")
            if out is not None and not out.dry:
                got.extend(_item_values(out.data, p["element"]))
    if ctx.live:
        ctx.output("values", dict(zip(nodes[:100], got[:100])))
        if expected:
            for node, have, want in zip(nodes, got, expected):
                ctx.check(f"value:{node}", _same(have, want, p["tolerance"]), f"got {have!r}, expected {want!r}")
        else:
            ctx.check("items_answered", len(got) == len(nodes), f"{len(got)} of {len(nodes)} items answered")


def _evaluate_support(ctx: ToolContext, ref: dict[str, str], nodes: list[str], extra: list[dict[str, str]], mode: str,
                      query: dict[str, Any]) -> None:
    """The debug evaluation (POST .../values/debug, body {request: {batchItems}} as verified live) or the guidance
    supporting info (POST .../values/supporting-info, body {batchItems}) of the same keys. A method created a moment ago
    may not be visible to them yet: 404 is read again a few times."""
    items = [{"key": [{"dimName": ctx.params["dimension"], "nodeName": node}] + extra} for node in nodes]
    if mode == "debug":
        key, path, body, q = "evaluation.debugMethod", {**ref, "values": "values"}, {"request": {"batchItems": items}}, {}
    else:
        key, path, body, q = "evaluation.getGuidanceSupportInfo", dict(ref), {"batchItems": items}, query
    out = must(ctx, ctx.call(key, path=path, query=q, body=body, expect=(200,), retry_on=(404,), attempts=5, delay_s=2,
                             label=mode), mode)
    if out.dry:
        return
    data = out.data
    ctx.output("answer_keys", sorted(data)[:20] if isinstance(data, dict) else type(data).__name__)
    results = data.get("itemResults") if isinstance(data, dict) else data if isinstance(data, list) else None
    if isinstance(results, list):
        ctx.output("items", len(results))
        ctx.check("items_answered", len(results) == len(nodes), f"{len(results)} of {len(nodes)} items answered")


def _versions(data: Any) -> list[str]:
    history = data.get("history") if isinstance(data, dict) else data if isinstance(data, list) else None
    return [str(h.get("version")) for h in history or [] if isinstance(h, dict) and h.get("version") is not None]


def _read_pricing_method(ctx: ToolContext) -> None:
    p = ctx.params
    name = p["name"]
    if p["by"] == "id":
        path = {"method-id": method_id(ctx, name, owned=False)}
        key, history, one = "evaluation.getById", "evaluation.getVersionsById", "evaluation.getVersionById"
    else:
        path = {"method-name": name}
        key, history, one = "evaluation.getByName", "evaluation.getVersionsByName", "evaluation.getVersionByName"
    out = must(ctx, ctx.call(key, path=path, expect=tuple(p["expect_status"])), "read pricing method")
    if not out.dry and isinstance(out.data, dict):
        ctx.output("id", out.data.get("id") or out.data.get("methodId"))
        ctx.output("elements", [e.get("name") for e in out.data.get("elements") or [] if isinstance(e, dict)])
        if out.status == 200 and p["by"] == "id":
            ctx.check("read:name", out.data.get("name") == name, f"the id answers the method {out.data.get('name')!r}")
    if not (out.dry or out.status == 200):
        return
    version = p["version"]
    if p["versions"] or version:
        hist = must(ctx, ctx.call(history, path=path, expect=(200,)), "read versions")
        if not hist.dry:
            found = _versions(hist.data)
            ctx.output("versions", found[:20])
            if version == "latest":
                version = found[0] if found else None
                if version is None:
                    ctx.check("versions:listed", False, "the history lists no version")
        elif version == "latest":
            version = ctx.placeholder("version")
    if version:
        got = must(ctx, ctx.call(one, path={**path, "version-id": str(version)}, expect=(200,), label=f"version {version}"),
                   f"read version {version}")
        if not got.dry and isinstance(got.data, dict):
            ctx.output("version", str(version))
            ctx.check("version:name", got.data.get("name") == name, f"version {version} is of {got.data.get('name')!r}")


def _delete_pricing_method(ctx: ToolContext) -> None:
    name = ctx.params["name"]
    rec = ctx.require("pricing_method", name, delete=True)
    if ctx.params["by"] == "id":
        if not rec.get("id"):
            raise ToolError(f"delete_pricing_method: the ledger has no id for {name} (its create answered without one).")
        key, path = "evaluation.deleteById", {"method-id": str(rec["id"])}
    else:
        key, path = "evaluation.deleteByName", {"method-name": name}
    out = must(ctx, ctx.call(key, path=path, expect=(204,), once=True), "delete pricing method")
    gone = ctx.poll("evaluation", "evaluation.getByName", path={"method-name": name}, until=lambda o: o.status == 404,
                    timeout_s=ctx.params["timeout_s"], label="gone", soft=True)
    ctx.deleted("pricing_method", name, out, gone=None if not ctx.live else bool(gone and gone.ok))


TIMEOUT = Param("timeout_s", "number", "max seconds to wait until the change is visible (backoff 1, 2, 4... s)", 60.0, minimum=0, maximum=900)


def _update_pricing_method(ctx: ToolContext) -> None:
    """Replace the elements of a method this session created (POST /method/name/{name} or /method/id/{id}) and read until
    they show."""
    p = ctx.params
    name = p["name"]
    ctx.require("pricing_method", name)
    specs = p["elements"] or ([{"kind": "formula", "formula": p["formula"]}] if p["formula"] else None)
    if not specs:
        raise ToolError("update_pricing_method: give elements (templates) or formula.")
    elements = [element(s, i) for i, s in enumerate(specs, start=1)]
    if p["by"] == "id":
        path = {"method-id": method_id(ctx, name, owned=True)}
        key, read = "evaluation.updateById", "evaluation.getById"
    else:
        path, key, read = {"method-name": name}, "evaluation.updateByName", "evaluation.getByName"
    must(ctx, ctx.call(key, path=path, body={"elements": elements}, expect=(200,)), "update pricing method")
    want = [e["formula"] for e in elements]
    ctx.poll("evaluation", read, path=path, timeout_s=p["timeout_s"], label="updated",
             until=lambda o: o.status == 200 and [e.get("formula") for e in (o.data or {}).get("elements") or []] == want)
    ctx.output("elements", [{"name": e["name"], "formula": e["formula"]} for e in elements])


def _rename_pricing_method(ctx: ToolContext) -> None:
    """Rename a method this session created, by its id (the only rename route; text body). The new name keeps the run
    tag; the ledger follows it, so later tools and the cleanup use the new name."""
    p = ctx.params
    old, new = p["name"], p["new_name"]
    found = ctx.require("pricing_method", old)
    if new == old:
        raise ToolError("rename_pricing_method: the new name is the current one.")
    mid = found.get("id")
    if not mid:
        raise ToolError(f"rename_pricing_method: the ledger has no id for {old} (its create answered without one).")
    ctx.claim(new)
    must(ctx, ctx.call("evaluation.renameById", path={"method-id": str(mid)}, body=new, expect=(204,)), f"rename {old} -> {new}")
    ctx.session.append({"type": "rename", "kind": "pricing_method", "name": old, "new": new, "tool": ctx.spec.name,
                        "invocation": ctx.invocation, "planned": not ctx.live})
    ctx.output("renamed", {old: new})
    ctx.poll("evaluation", "evaluation.getByName", path={"method-name": new}, timeout_s=p["timeout_s"], label=f"renamed {new}",
             until=lambda o: o.status == 200 and str((o.data or {}).get("id") or (o.data or {}).get("methodId")) == str(mid))
    ctx.poll("evaluation", "evaluation.getByName", path={"method-name": old}, timeout_s=p["timeout_s"], label=f"{old} gone",
             until=lambda o: o.status == 404, soft=True)


def _names(data: Any, key: str) -> list[str]:
    items = data.get(key) if isinstance(data, dict) else data
    return [str(i.get("name") if isinstance(i, dict) else i) for i in items or []]


def _formula_catalog(ctx: ToolContext) -> None:
    """Read-only: the formula functions and operators the evaluation service offers (and the details of some)."""
    p = ctx.params
    funcs = must(ctx, ctx.call("evaluation.getFunctions", expect=(200,)), "functions")
    ops = must(ctx, ctx.call("evaluation.getOperators", expect=(200,)), "operators")
    details = None
    if p["details"]:
        details = must(ctx, ctx.call("evaluation.getDetailedFunctions", body=[str(n) for n in p["details"]], expect=(200,)),
                       "function details")
        must(ctx, ctx.call("evaluation.getFunctionByName", path={"name": str(p["details"][0])}, expect=(200,)), "one function")
    if p["operator_details"]:
        listed = [] if ops.dry else _names(ops.data, "operators")
        operator = p["operator"] or (listed[0] if listed else ctx.placeholder("operator") if ops.dry else None)
        if operator:
            got = must(ctx, ctx.call("evaluation.getOperatorByName", path={"name": operator}, expect=(200,)), "one operator")
            if not got.dry:
                ctx.output("operator", operator)
        else:
            ctx.check("catalog:operator", False, "no operator listed to read in detail")
    if funcs.dry:
        return
    fn, op = _names(funcs.data, "functions"), _names(ops.data, "operators")
    ctx.output("functions", len(fn))
    ctx.output("operators", len(op))
    ctx.check("catalog:functions", len(fn) >= p["min_functions"], f"{len(fn)} functions")
    for want in p["expect_functions"] or []:
        ctx.check(f"catalog:{want}", want in fn, f"{want} {'listed' if want in fn else 'missing'}")
    if details is not None and not details.dry:
        ctx.output("details", len(details.data) if isinstance(details.data, list) else None)


# ------------------------------------------------------------------------------------------------ tenant configuration (EC)
# Credentials and request preprocessors live under /configure (tenant settings): EC accounts in qa2 only (user decision
# 2026-11-27, disruptive-on-run-owned-objects in catalog/lifecycles.yaml). Payloads of lifecycle evaluation-configuration
# (verified live on RTPE-EC, QA2026112804444HNA).

PLACEHOLDER = "rtpe-qa-placeholder"
DROP_OVERRIDES = '{ "batchItems": [for (.batchItems) { * - "overrides": . }] } // drop overrides'


def _placeholder(ctx: ToolContext, value: str) -> str:
    """A credential value is always a placeholder: a real secret never goes into a request, a ledger or a report."""
    if not str(value).startswith(PLACEHOLDER):
        raise ToolError(f"{ctx.spec.name}: the value must start with {PLACEHOLDER!r} (never a real secret).")
    return str(value)


def _create_credential(ctx: ToolContext) -> None:
    p = ctx.params
    name = p["name"]
    out = must(ctx, ctx.call("evaluation.create", body={"name": name, "value": _placeholder(ctx, p["value"])}, expect=(200, 201)),
               "create credential")
    ctx.created("credential", name, out, cleanup=("delete_credential", {"name": name}),
                delete={"call": "evaluation.delete", "path": {"name": name}})
    ctx.output("name", name)
    ctx.poll("evaluation", "evaluation.get", path={"name": name}, timeout_s=p["timeout_s"], label="credential",
             until=lambda o: o.status == 200 and (o.data or {}).get("name") == name)


def _update_credential(ctx: ToolContext) -> None:
    p = ctx.params
    name = p["name"]
    ctx.require("credential", name)
    must(ctx, ctx.call("evaluation.update", path={"name": name}, body={"name": name, "value": _placeholder(ctx, p["value"])},
                       expect=(200,)), "update credential")
    ctx.output("updated", name)  # the service obfuscates values on read: only the name is checked
    ctx.poll("evaluation", "evaluation.get", path={"name": name}, timeout_s=p["timeout_s"], label="credential",
             until=lambda o: o.status == 200 and (o.data or {}).get("name") == name)


def _delete_credential(ctx: ToolContext) -> None:
    name = ctx.params["name"]
    ctx.require("credential", name, delete=True)
    out = must(ctx, ctx.call("evaluation.delete", path={"name": name}, expect=(204,), once=True), "delete credential")
    gone = ctx.poll("evaluation", "evaluation.get", path={"name": name}, until=lambda o: o.status == 404,
                    timeout_s=ctx.params["timeout_s"], label="gone", soft=True)
    ctx.deleted("credential", name, out, gone=None if not ctx.live else bool(gone and gone.ok))


def _stages(p: dict[str, Any]) -> list[dict[str, Any]]:
    return p["stages"] or [{"type": "transform", "request": p["request"]}]


def _first_request(data: Any) -> Any:
    stages = (data or {}).get("stages") if isinstance(data, dict) else None
    return stages[0].get("request") if stages and isinstance(stages[0], dict) else None


def _create_preprocessor(ctx: ToolContext) -> None:
    """A request preprocessor for a method this session created (it is addressed by the method's name)."""
    p = ctx.params
    method = p["method"]
    ctx.require("pricing_method", method)
    stages = _stages(p)
    out = must(ctx, ctx.call("evaluation.create_1", body={"methodName": method, "stages": stages}, expect=(201,)),
               "create preprocessor")
    ctx.created("preprocessor", method, out, parent={"kind": "pricing_method", "name": method},
                cleanup=("delete_preprocessor", {"method": method}),
                delete={"call": "evaluation.delete_2", "path": {"methodName": method}})
    ctx.output("method", method)
    ctx.poll("evaluation", "evaluation.get_3", path={"methodName": method}, timeout_s=p["timeout_s"], label="preprocessor",
             until=lambda o: o.status == 200 and (o.data or {}).get("methodName") == method)


def _update_preprocessor(ctx: ToolContext) -> None:
    p = ctx.params
    method = p["method"]
    ctx.require("preprocessor", method)
    stages = _stages(p)
    must(ctx, ctx.call("evaluation.update_2", path={"methodName": method}, body={"methodName": method, "stages": stages},
                       expect=(200,)), "update preprocessor")
    want = stages[0].get("request")
    ctx.poll("evaluation", "evaluation.get_3", path={"methodName": method}, timeout_s=p["timeout_s"], label="updated",
             until=lambda o: o.status == 200 and _first_request(o.data) == want)
    ctx.output("stages", len(stages))


def _delete_preprocessor(ctx: ToolContext) -> None:
    method = ctx.params["method"]
    ctx.require("preprocessor", method, delete=True)
    out = must(ctx, ctx.call("evaluation.delete_2", path={"methodName": method}, expect=(204,), once=True), "delete preprocessor")
    gone = ctx.poll("evaluation", "evaluation.get_3", path={"methodName": method}, until=lambda o: o.status == 404,
                    timeout_s=ctx.params["timeout_s"], label="gone", soft=True)
    ctx.deleted("preprocessor", method, out, gone=None if not ctx.live else bool(gone and gone.ok),
                parent={"kind": "pricing_method", "name": method})


CONFIG_READS = {  # what -> (operation, accepted statuses)
    "credentials": ("evaluation.getAll", (200,)),
    "preprocessors": ("evaluation.getAll_1", (200,)),
    "iteration_limits": ("evaluation.get_1", (200, 404)),  # 404 EVAL-016011: none configured (catalog/sweep.yaml)
    "post_conversion": ("evaluation.get_2", (200,)),
    "rate_throttling": ("evaluation.get_4", (200,)),
}
_WRAPPERS = ("names", "credentials", "preprocessors", "items", "content", "configurations", "data")


def config_names(data: Any) -> list[str]:
    """The names in a configuration list answer, whatever its shape: the spec says an array of names, the credential list
    answers an object (verified-behavior list-shapes-differ). Only names are taken: values never leave this function."""
    if isinstance(data, list):
        out = []
        for item in data:
            if isinstance(item, dict):
                name = item.get("name") or item.get("methodName")
                if name:
                    out.append(str(name))
            elif isinstance(item, (str, int)) and not isinstance(item, bool):
                out.append(str(item))
        return out
    if isinstance(data, dict):
        for key in _WRAPPERS:
            if isinstance(data.get(key), (list, dict)):
                return config_names(data[key])
        if data and all(isinstance(v, dict) for v in data.values()):
            return [str(v.get("name") or v.get("methodName") or k) for k, v in data.items()]
        return [str(k) for k in data]  # a map name -> entry: its keys are the names
    return []


def _read_evaluation_configuration(ctx: ToolContext) -> None:
    """Read-only: the tenant's evaluation configuration. Credential and preprocessor lists give a count and only the names
    that carry this session's run tag (never a value: the credential list answers each credential with its value, so its
    body is not kept even in an error message); limits and settings give their numbers and flags (no tenant id)."""
    p = ctx.params
    what = p["what"] or list(CONFIG_READS)
    unknown = [w for w in what if w not in CONFIG_READS]
    if unknown:
        raise ToolError(f"read_evaluation_configuration: unknown {', '.join(unknown)} (one of {', '.join(CONFIG_READS)}).")
    ledger = ctx.session.ledger()
    for item in what:
        key, statuses = CONFIG_READS[item]
        secret = item in ("credentials", "preprocessors")
        out = must(ctx, ctx.call(key, expect=statuses, label=item, max_chars=0 if secret else 600), item)
        if out.dry:
            continue
        data = out.data
        if secret:
            names = config_names(data)
            own = [n for n in names if ctx.tag in n]
            ctx.output(item, {"count": len(names), "own": own})
            kind = "credential" if item == "credentials" else "preprocessor"
            for rec in ledger.creates():
                if rec.get("kind") == kind and ledger.find(kind, rec["name"], target=ctx.client.target):
                    ctx.check(f"{item}:{rec['name']}", rec["name"] in names, "listed" if rec["name"] in names else "not listed")
        elif out.status == 404:
            ctx.output(item, "not configured")
            ctx.check(f"{item}:documented_404", out.error_id == "EVAL-016011",
                      f"404 {out.error_id} (documented: EVAL-016011, iteration limits not configured for the tenant)")
        elif item == "iteration_limits":
            ctx.output(item, {k: (data or {}).get(k) for k in ("requestLimit", "functionLimit")})
        elif item == "post_conversion":
            ctx.output(item, {k: (data or {}).get(k) for k in ("onError", "enabled")})
        else:
            data = data or {}
            limits = data.get("itemsPerMinuteLimits")
            ctx.output(item, {**{k: data.get(k) for k in ("enabled", "lenient", "itemsPerMinuteLimit", "defaultItemsPerMinuteLimit")},
                              "app_limits": len(limits) if isinstance(limits, list) else None})


def _scale_request(ctx: ToolContext) -> None:
    """The scale routes. No API creates a scale component (lifecycle evaluation-methods, catalog/load-reads.yaml
    negative), so with the default component (the session's tag, which no component has) the tool measures the
    documented error path: request and metadata answer 400/404, the batch 200 with a per-item error EVAL-018002."""
    p = ctx.params
    component, missing = p["component"], p["expect_missing"]
    key = [{"dimName": p["dimension"], "nodeName": str(p["node"])}]
    currency = p["currency"] or dataset_value(ctx.client.target, "currency", ctx.client, ctx.live) or "USD"
    what = p["what"] or ["request", "batch", "metadata"]
    if missing:
        ctx.note("documented error path: no scale component exists and no API creates one; this measures the error "
                 "answers, not a scale calculation")
    path = {"component": component}
    for item in what:
        if item == "request":
            body = {"key": key, "currency": currency, "on": p["on"]}
            out = must(ctx, ctx.call("evaluation.request", path=path, body=body, expect=(400, 404) if missing else (200,),
                                     label=item), "scale request")
        elif item == "batch":
            body = {"scales": [{"key": key, "baseValue": p["base_value"], "currency": currency, "on": p["on"]}]}
            out = must(ctx, ctx.call("evaluation.requestBatch", path=path, body=body, expect=(200,), label=item), "scale batch")
            if not out.dry and missing:
                scales = (out.data or {}).get("scales") if isinstance(out.data, dict) else None
                error = (scales[0].get("error") or {}) if scales and isinstance(scales[0], dict) else {}
                ctx.check("batch:EVAL-018002", error.get("errorID") == "EVAL-018002",
                          f"per-item error {error.get('errorID')!r} (documented: EVAL-018002, unknown scale component)")
        elif item == "metadata":
            out = must(ctx, ctx.call("evaluation.getScaleMetadata", path=path, expect=(400, 404) if missing else (200,),
                                     label=item), "scale metadata")
        else:
            raise ToolError(f"scale_request: unknown {item!r} (request, batch, metadata).")
        if not out.dry:
            ctx.output(item, {"status": out.status, "error_id": out.error_id})


CREDENTIAL_VALUE = Param("value", "string", f"placeholder value (must start with {PLACEHOLDER!r}; never a real secret)",
                         f"{PLACEHOLDER}-not-a-secret")
STAGES = (Param("request", "string", "request transform of a single transform stage", DROP_OVERRIDES),
          Param("stages", "array", "full stages [{type, request}] instead of request", None, items="object"))
CONFIG_NOTE = "EC accounts in qa2 only: /configure is tenant configuration (lifecycle evaluation-configuration)"


TOOLS_MORE = [
    ToolSpec("update_pricing_method", "evaluation", "Replace the elements of a method this session created (by its name or "
             "its id) and read until they show.",
             "write-own", (Param("name", "string", "method name (ledger)"),
                           Param("elements", "array", "element templates (as create_pricing_method)", None, items="object"),
                           Param("formula", "string", "shortcut: one free-formula element", None), BY, TIMEOUT),
             _update_pricing_method, requires=("pricing_method",),
             operations=("evaluation.updateByName", "evaluation.getByName", "evaluation.updateById", "evaluation.getById"),
             types=("e2e", "functional")),
    ToolSpec("rename_pricing_method", "evaluation", "Rename a method this session created (by its id, text body; the new name "
             "keeps the run tag and the ledger follows it) and read until the new name answers with the same id.",
             "write-own", (Param("name", "string", "current method name (ledger)"),
                           Param("new_name", "string", "new name (must carry the run tag)", "${tag}_PM_R"), TIMEOUT),
             _rename_pricing_method, requires=("pricing_method",),
             operations=("evaluation.renameById", "evaluation.getByName"), types=("e2e", "functional")),
    ToolSpec("formula_catalog", "evaluation", "Read-only: formula functions and operators (counts, expected functions, details "
             "of functions and of one operator).",
             "read", (Param("expect_functions", "array", "functions that must be listed", ["SUM"], items="string"),
                      Param("min_functions", "integer", "minimum number of functions", 10, minimum=0),
                      Param("details", "array", "function names to read in detail", ["SUM"], items="string"),
                      Param("operator_details", "boolean", "read one operator in detail (getOperatorByName)", True),
                      Param("operator", "string", "operator to read in detail (default: the first one listed)", None)),
             _formula_catalog, operations=("evaluation.getFunctions", "evaluation.getOperators", "evaluation.getDetailedFunctions",
                                           "evaluation.getFunctionByName", "evaluation.getOperatorByName"),
             types=("functional", "smoke", "e2e")),
    ToolSpec("read_evaluation_configuration", "evaluation", "Read-only: the tenant's evaluation configuration (credential and "
             "preprocessor lists as a count plus this session's own names, never a value; iteration limits, post-conversion "
             "and rate throttling as numbers and flags). 404 EVAL-016011 on iteration limits = none configured (documented).",
             "read", (Param("what", "array", "what to read: credentials, preprocessors, iteration_limits, post_conversion, "
                            "rate_throttling (default: all)", None, items="string"),),
             _read_evaluation_configuration,
             operations=("evaluation.getAll", "evaluation.getAll_1", "evaluation.get_1", "evaluation.get_2", "evaluation.get_4"),
             types=("smoke", "functional", "e2e"),
             notes="credential values are never kept: the list body is withheld even from error messages; only names with "
                   "the session's run tag and counts are output"),
    ToolSpec("scale_request", "evaluation", "Read-only: the scale routes (request, batch, default metadata). No API creates a "
             "scale component, so by default it measures the documented error path: request and metadata 400/404, the "
             "batch 200 with a per-item error EVAL-018002.",
             "read", (Param("component", "string", "scale component (default: the session's tag, which no component has)",
                            "${tag}_NO_SCALE"),
                      Param("expect_missing", "boolean", "the component does not exist: expect the documented errors", True),
                      Param("dimension", "string", "dimension of the key", "DIM1"),
                      Param("node", "string", "node of the key", "1"),
                      Param("currency", "string", "currency (default: the account dataset's)", None),
                      Param("base_value", "number", "base value of the batch item", 1),
                      Param("on", "string", "date and time of the request", "2026-01-01T00:00:00"),
                      Param("what", "array", "routes: request, batch, metadata (default: all)", None, items="string")),
             _scale_request,
             operations=("evaluation.request", "evaluation.requestBatch", "evaluation.getScaleMetadata"),
             types=("functional", "contract"),
             notes="documented error path: the verdict measures the error answers, not a scale calculation"),
    ToolSpec("create_credential", "evaluation", "EC accounts only: create a run-tagged credential entry with a placeholder "
             "value (never a real secret) and read it back; its delete is the cleanup.",
             "write-own", (Param("name", "string", "credential name (must carry the run tag)", "${tag}_CR"), CREDENTIAL_VALUE, TIMEOUT),
             _create_credential, produces=("credential",), cleanup="delete_credential", ec_only=True,
             operations=("evaluation.create", "evaluation.get"), types=("e2e", "functional"), notes=CONFIG_NOTE),
    ToolSpec("update_credential", "evaluation", "EC accounts only: give a credential this session created another placeholder "
             "value (values are obfuscated on read: the name is checked).",
             "write-own", (Param("name", "string", "credential name (ledger)"),
                           Param("value", "string", f"placeholder value (must start with {PLACEHOLDER!r})", f"{PLACEHOLDER}-2"),
                           TIMEOUT),
             _update_credential, requires=("credential",), ec_only=True, operations=("evaluation.update", "evaluation.get"),
             types=("e2e", "functional"), notes=CONFIG_NOTE),
    ToolSpec("delete_credential", "evaluation", "EC accounts only: delete a credential this session created (sent once) and "
             "read until 404.",
             "write-own", (Param("name", "string", "credential name (ledger)"), TIMEOUT), _delete_credential,
             requires=("credential",), ec_only=True, operations=("evaluation.delete", "evaluation.get"),
             types=("e2e", "functional"), notes=CONFIG_NOTE),
    ToolSpec("create_preprocessor", "evaluation", "EC accounts only: a request preprocessor (transform stages) for a method "
             "this session created; read back by the method's name; its delete is the cleanup.",
             "write-own", (Param("method", "string", "pricing method name (ledger)"), *STAGES, TIMEOUT),
             _create_preprocessor, requires=("pricing_method",), produces=("preprocessor",), cleanup="delete_preprocessor",
             ec_only=True, operations=("evaluation.create_1", "evaluation.get_3"), types=("e2e", "functional"), notes=CONFIG_NOTE),
    ToolSpec("update_preprocessor", "evaluation", "EC accounts only: replace the stages of a preprocessor this session created "
             "and read until they show.",
             "write-own", (Param("method", "string", "pricing method name of the preprocessor (ledger)"), *STAGES, TIMEOUT),
             _update_preprocessor, requires=("preprocessor",), ec_only=True,
             operations=("evaluation.update_2", "evaluation.get_3"), types=("e2e", "functional"), notes=CONFIG_NOTE),
    ToolSpec("delete_preprocessor", "evaluation", "EC accounts only: delete a preprocessor this session created (sent once) "
             "and read until 404.",
             "write-own", (Param("method", "string", "pricing method name of the preprocessor (ledger)"), TIMEOUT),
             _delete_preprocessor, requires=("preprocessor",), ec_only=True,
             operations=("evaluation.delete_2", "evaluation.get_3"), types=("e2e", "functional"), notes=CONFIG_NOTE),
]

TOOLS = [
    ToolSpec("create_pricing_method", "evaluation", "Create a pricing method from element templates (lookup result, dimension "
             "value, constant, free formula).",
             "write-own", (Param("name", "string", "method name (must carry the run tag)", "${tag}_PM"),
                           Param("elements", "array", "element templates [{kind: lookup|dim_value|constant|formula, ...}]", None,
                                 items="object"),
                           Param("lookups", "array", "shortcut: one lookup-result element per table", None, items="string"),
                           Param("column", "string", "column of the lookup shortcut", "col1"),
                           Param("effective_start", "string", "effective start", "2025-01-01"),
                           Param("effective_end", "string", "effective end", "2035-12-31"),
                           Param("description", "string", "description", None), TIMEOUT),
             _create_pricing_method, requires=("lookup_table",), produces=("pricing_method",), cleanup="delete_pricing_method",
             operations=("evaluation.add", "evaluation.getByName"), component="create_pricing_method", types=("e2e", "functional")),
    ToolSpec("evaluate_price_items", "evaluation", "Evaluate a pricing method (by its name or id) for node keys: batch v1/v2 "
             "with an optional target currency, one request per key (single), the debug evaluation or the guidance "
             "supporting info; with expected values it reads until they appear and times it.",
             "read", (Param("method", "string", "pricing method name (any: evaluating datasets changes nothing)"),
                      Param("dimension", "string", "dimension of the keys"),
                      Param("nodes", "array", "node names", items="string"),
                      Param("extra_key", "array", "fixed key parts [{dimension, node}]", None, items="object"),
                      Param("mode", "string", "values (batch), single (GET .../values/key;D=node per key, at most "
                            f"{SINGLE_MAX}), debug (.../values/debug) or supporting_info (.../values/supporting-info)",
                            "values", enum=("values", "single", "debug", "supporting_info")),
                      BY,
                      Param("version", "string", "v1 (batch) or v2", "v1", enum=("v1", "v2")),
                      Param("currency", "string", "target currency (cur)", None),
                      Param("on", "string", "evaluation date and time, ISO 8601 (2026-11-30 or 2026-11-30T13:45:26); default: "
                            "not sent = the service's current date and time (a date alone means midnight)", None),
                      Param("expected", "array", "expected value of the element per node", None, items="any"),
                      Param("element", "integer", "element index whose value is checked", -1),
                      Param("tolerance", "number", "numeric tolerance", 1e-6, minimum=0),
                      Param("batch_size", "integer", "items per request", 100, minimum=1, maximum=1000), TIMEOUT),
             _evaluate_price_items, requires=("nodes", "records", "pricing_method"),
             operations=("evaluation.getValues", "evaluation.getValuesV2", "evaluation.getValue", "evaluation.debugMethod",
                         "evaluation.getGuidanceSupportInfo", "evaluation.getByName"),
             component="evaluate_price_items", types=("functional", "e2e", "smoke")),
    ToolSpec("read_pricing_method", "evaluation", "Read a pricing method by its name or id (and its version history, and one "
             "version: a number or latest).",
             "read", (Param("name", "string", "method name"), BY,
                      Param("versions", "boolean", "also read the version history", False),
                      Param("version", "string", "also read one version: its number, or latest (the first of the history)",
                            None),
                      Param("expect_status", "array", "accepted statuses", [200], items="integer")),
             _read_pricing_method, requires=("pricing_method",),
             operations=("evaluation.getByName", "evaluation.getVersionsByName", "evaluation.getVersionByName",
                         "evaluation.getById", "evaluation.getVersionsById", "evaluation.getVersionById"),
             component="read_pricing_method", types=("functional", "smoke", "e2e")),
    ToolSpec("delete_pricing_method", "evaluation", "Delete a pricing method this session created, by its name or id (sent "
             "once), and check it is gone.",
             "write-own", (Param("name", "string", "method name (ledger)"), BY, TIMEOUT),
             _delete_pricing_method, requires=("pricing_method",),
             operations=("evaluation.deleteByName", "evaluation.deleteById", "evaluation.getByName"),
             component="delete_pricing_method", types=("e2e", "functional")),
]

TOOLS += TOOLS_MORE
