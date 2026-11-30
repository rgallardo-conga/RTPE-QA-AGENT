"""Evaluation tools: a pricing method from element templates, its evaluation (v1/v2, batch, expected values), reads and
the delete.

A pricing method needs every object its formulas reference (lookup tables, dimensions); an evaluation needs the method
and keys that exist, and records when it asserts values. The target currency of an evaluation (`currency`) is converted
by the service with the tenant's conversions (query parameter cur).
"""

from __future__ import annotations

from typing import Any

from .common import chunks, must
from .core import Param, ToolContext, ToolError, ToolSpec

LOOKUP_FORMULA = 'LOOKUP_RESULT(LOOKUP(SEARCH,"{table}",CURRDATE("CST")),DECIMAL_COLUMN,"{column}")'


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


def _evaluate_price_items(ctx: ToolContext) -> None:
    p = ctx.params
    nodes = [str(n) for n in p["nodes"]]
    extra = [{"dimName": str(k["dimension"]), "nodeName": str(k["node"])} for k in p["extra_key"] or []]
    expected = [str(v) for v in p["expected"]] if p["expected"] else []
    if expected and len(expected) != len(nodes):
        raise ToolError("evaluate_price_items: one expected value per node.")
    op = "evaluation.getValuesV2" if p["version"] == "v2" else "evaluation.getValues"
    # without `on` the service evaluates at its own current date and time; a date alone means midnight, so a method
    # updated today would be evaluated with its previous version (verified-behavior evaluation-method-update-effective-now)
    query = {"on": p["on"]} if p["on"] else {}
    if p["currency"]:
        if p["version"] == "v2":
            raise ToolError("evaluate_price_items: the v2 batch takes no target currency (cur); use version v1.")
        query["cur"] = p["currency"]
    path = {"method-reference-type": "name", "method-reference": p["method"], "values": "values"}
    got: list[Any] = []
    for n, batch in enumerate(chunks(nodes, p["batch_size"]), start=1):
        body = {"batchItems": [{"key": [{"dimName": p["dimension"], "nodeName": node}] + extra} for node in batch]}
        want = expected[(n - 1) * p["batch_size"]:(n - 1) * p["batch_size"] + len(batch)]
        if want:  # evaluation sees lookup and dimension writes later: read until consistent, time it
            out = ctx.poll("evaluation", op, path=path, query=query, body=body, timeout_s=p["timeout_s"], label=f"batch {n}",
                           until=lambda o, w=want: o.status == 200 and all(
                               _same(a, b, p["tolerance"]) for a, b in zip(_item_values(o.data, p["element"]), w)))
        else:
            out = must(ctx, ctx.call(op, path=path, query=query, body=body, expect=(200,), label=f"batch {n}"), f"evaluate batch {n}")
        if out is not None and not out.dry:
            got.extend(_item_values(out.data, p["element"]))
    if ctx.live:
        ctx.output("values", dict(zip(nodes[:100], got[:100])))
        if expected:
            for node, have, want in zip(nodes, got, expected):
                ctx.check(f"value:{node}", _same(have, want, p["tolerance"]), f"got {have!r}, expected {want!r}")
        else:
            ctx.check("items_answered", len(got) == len(nodes), f"{len(got)} of {len(nodes)} items answered")


def _read_pricing_method(ctx: ToolContext) -> None:
    p = ctx.params
    out = must(ctx, ctx.call("evaluation.getByName", path={"method-name": p["name"]}, expect=tuple(p["expect_status"])),
               "read pricing method")
    if not out.dry and isinstance(out.data, dict):
        ctx.output("id", out.data.get("id") or out.data.get("methodId"))
        ctx.output("elements", [e.get("name") for e in out.data.get("elements") or [] if isinstance(e, dict)])
    if p["versions"]:
        must(ctx, ctx.call("evaluation.getVersionsByName", path={"method-name": p["name"]}, expect=(200,)), "read versions")


def _delete_pricing_method(ctx: ToolContext) -> None:
    name = ctx.params["name"]
    ctx.require("pricing_method", name, delete=True)
    out = must(ctx, ctx.call("evaluation.deleteByName", path={"method-name": name}, expect=(204,), once=True),
               "delete pricing method")
    gone = ctx.poll("evaluation", "evaluation.getByName", path={"method-name": name}, until=lambda o: o.status == 404,
                    timeout_s=ctx.params["timeout_s"], label="gone", soft=True)
    ctx.deleted("pricing_method", name, out, gone=None if not ctx.live else bool(gone and gone.ok))


TIMEOUT = Param("timeout_s", "number", "max seconds to wait until the change is visible (backoff 1, 2, 4... s)", 60.0, minimum=0, maximum=900)


def _update_pricing_method(ctx: ToolContext) -> None:
    """Replace the elements of a method this session created (POST /method/name/{name}) and read until they show."""
    p = ctx.params
    name = p["name"]
    ctx.require("pricing_method", name)
    specs = p["elements"] or ([{"kind": "formula", "formula": p["formula"]}] if p["formula"] else None)
    if not specs:
        raise ToolError("update_pricing_method: give elements (templates) or formula.")
    elements = [element(s, i) for i, s in enumerate(specs, start=1)]
    must(ctx, ctx.call("evaluation.updateByName", path={"method-name": name}, body={"elements": elements}, expect=(200,)),
         "update pricing method")
    want = [e["formula"] for e in elements]
    ctx.poll("evaluation", "evaluation.getByName", path={"method-name": name}, timeout_s=p["timeout_s"], label="updated",
             until=lambda o: o.status == 200 and [e.get("formula") for e in (o.data or {}).get("elements") or []] == want)
    ctx.output("elements", [{"name": e["name"], "formula": e["formula"]} for e in elements])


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
    if funcs.dry:
        return

    def names(data: Any, key: str) -> list[str]:
        items = data.get(key) if isinstance(data, dict) else data
        return [str(i.get("name") if isinstance(i, dict) else i) for i in items or []]

    fn, op = names(funcs.data, "functions"), names(ops.data, "operators")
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


CREDENTIAL_VALUE = Param("value", "string", f"placeholder value (must start with {PLACEHOLDER!r}; never a real secret)",
                         f"{PLACEHOLDER}-not-a-secret")
STAGES = (Param("request", "string", "request transform of a single transform stage", DROP_OVERRIDES),
          Param("stages", "array", "full stages [{type, request}] instead of request", None, items="object"))
CONFIG_NOTE = "EC accounts in qa2 only: /configure is tenant configuration (lifecycle evaluation-configuration)"


TOOLS_MORE = [
    ToolSpec("update_pricing_method", "evaluation", "Replace the elements of a method this session created and read until "
             "they show.",
             "write-own", (Param("name", "string", "method name (ledger)"),
                           Param("elements", "array", "element templates (as create_pricing_method)", None, items="object"),
                           Param("formula", "string", "shortcut: one free-formula element", None), TIMEOUT),
             _update_pricing_method, requires=("pricing_method",),
             operations=("evaluation.updateByName", "evaluation.getByName"), types=("e2e", "functional")),
    ToolSpec("formula_catalog", "evaluation", "Read-only: formula functions and operators (counts, expected functions, details).",
             "read", (Param("expect_functions", "array", "functions that must be listed", ["SUM"], items="string"),
                      Param("min_functions", "integer", "minimum number of functions", 10, minimum=0),
                      Param("details", "array", "function names to read in detail", ["SUM"], items="string")),
             _formula_catalog, operations=("evaluation.getFunctions", "evaluation.getOperators", "evaluation.getDetailedFunctions",
                                           "evaluation.getFunctionByName"), types=("functional", "smoke", "e2e")),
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
    ToolSpec("evaluate_price_items", "evaluation", "Evaluate a pricing method for node keys (v1 or v2, batches, optional target "
             "currency); with expected values it reads until they appear and times it.",
             "read", (Param("method", "string", "pricing method name (any: evaluating datasets changes nothing)"),
                      Param("dimension", "string", "dimension of the keys"),
                      Param("nodes", "array", "node names", items="string"),
                      Param("extra_key", "array", "fixed key parts [{dimension, node}]", None, items="object"),
                      Param("version", "string", "v1 (batch) or v2", "v1", enum=("v1", "v2")),
                      Param("currency", "string", "target currency (cur)", None),
                      Param("on", "string", "evaluation date and time, ISO 8601 (2026-11-30 or 2026-11-30T13:45:26); default: "
                            "not sent = the service's current date and time (a date alone means midnight)", None),
                      Param("expected", "array", "expected value of the element per node", None, items="any"),
                      Param("element", "integer", "element index whose value is checked", -1),
                      Param("tolerance", "number", "numeric tolerance", 1e-6, minimum=0),
                      Param("batch_size", "integer", "items per request", 100, minimum=1, maximum=1000), TIMEOUT),
             _evaluate_price_items, requires=("nodes", "records", "pricing_method"),
             operations=("evaluation.getValues", "evaluation.getValuesV2"), component="evaluate_price_items",
             types=("functional", "e2e", "smoke")),
    ToolSpec("read_pricing_method", "evaluation", "Read a pricing method (and its versions).",
             "read", (Param("name", "string", "method name"), Param("versions", "boolean", "also read the versions", False),
                      Param("expect_status", "array", "accepted statuses", [200], items="integer")),
             _read_pricing_method, requires=("pricing_method",), operations=("evaluation.getByName", "evaluation.getVersionsByName"),
             component="read_pricing_method", types=("functional", "smoke", "e2e")),
    ToolSpec("delete_pricing_method", "evaluation", "Delete a pricing method this session created (sent once) and check it is gone.",
             "write-own", (Param("name", "string", "method name (ledger)"), TIMEOUT),
             _delete_pricing_method, requires=("pricing_method",), operations=("evaluation.deleteByName", "evaluation.getByName"),
             component="delete_pricing_method", types=("e2e", "functional")),
]

TOOLS += TOOLS_MORE
