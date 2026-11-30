"""Conversion unit tools: unit categories, units and unit conversions (the conversion service's /unit routes).

Writing them needs a privilege that only company-p holds among the cataloged accounts: control-developers and rtpe-ec
answer 403 CONV-000403 (account gap, catalog/lifecycles.yaml conversion-units.account_gap), so a live write with them is
refused before anything is sent; company-p needs the user's approval before every use (catalog/approvals.yaml).
Payloads of lifecycle conversion-units (verified live on CompanyP, qa2, QA202611280456272F). Unit versions
(/unit/version) change the whole tenant's unit configuration and stay excluded. Every delete is sent once.
"""

from __future__ import annotations

from typing import Any

from .. import catalog
from .common import must
from .core import Param, ToolContext, ToolError, ToolSpec

LOCALE = "en-US"
EFFECTIVE = "2025-01-01T12:00"


def _label(name: str) -> dict[str, str]:
    return {"locale": LOCALE, "value": name}


def unit_gap() -> dict[str, Any]:
    return dict(catalog.load("lifecycles")["lifecycles"]["conversion-units"].get("account_gap") or {})


def _privileged(ctx: ToolContext) -> None:
    """Live unit writes only with an account that holds the privilege (dry runs plan with any account)."""
    gap = unit_gap()
    account = ctx.client.target.service_account.name
    if ctx.live and account in (gap.get("accounts") or []):
        raise ToolError(f"{ctx.spec.name}: account gap: {account} answers {gap.get('answer')} (catalog/lifecycles.yaml "
                        f"conversion-units.account_gap; evidence {gap.get('evidence')}). Valid: {', '.join(gap.get('use') or [])}, "
                        "which needs the user's approval before every use.")


def _item_errors(ctx: ToolContext, out: Any, key: str) -> None:
    """The /unit upserts answer 200 with a per-item error instead of 4xx: an item error means nothing was written."""
    if out.dry:
        return
    errors = [i.get("error") for i in (out.data or {}).get(key) or [] if isinstance(i, dict) and i.get("error")] \
        if isinstance(out.data, dict) else []
    if errors:
        ctx.fail(f"{out.key} answered {out.status} with item errors: {errors[:3]}")


def _upsert_unit_category(ctx: ToolContext) -> None:
    p = ctx.params
    _privileged(ctx)
    name, default = p["category"], p["default_unit"]
    if ctx.tag not in default:
        raise ToolError(f"upsert_unit_category: the default unit {default!r} must carry the session's run tag {ctx.tag}.")
    body = {"categories": [{"name": name, "defaultUnit": {"name": default}, "label": _label(name), "labels": [_label(name)]}]}
    out = must(ctx, ctx.call("conversion.upsertCategory", body=body, expect=(200,)), "upsert unit category")
    _item_errors(ctx, out, "categories")
    ctx.created("unit_category", name, out, cleanup=("delete_unit_category", {"category": name}),
                delete={"call": "conversion.deleteCategory", "path": {"category": name}})
    ctx.output("category", name)
    ctx.output("default_unit", default)
    ctx.poll("conversion", "conversion.getCategory", path={"category": name}, timeout_s=p["timeout_s"], label="category")


def _upsert_units(ctx: ToolContext) -> None:
    p = ctx.params
    _privileged(ctx)
    category = p["category"]
    ctx.require("unit_category", category)
    names = [str(u) for u in p["units"]]
    if not names:
        raise ToolError("upsert_units: units is empty.")
    items = [{"name": u, "category": category, "label": _label(u), "labels": [_label(u)],
              "symbols": [{"locale": LOCALE, "left": "", "right": u[-2:].lower()}]} for u in names]
    out = must(ctx, ctx.call("conversion.upsertUom", body={"units": items}, expect=(200,)), "upsert units")
    _item_errors(ctx, out, "units")
    for u in names:
        ctx.created("unit", u, out, parent={"kind": "unit_category", "name": category}, cleanup=("delete_unit", {"unit": u}),
                    delete={"call": "conversion.deleteUom", "path": {"unit": u}})
    ctx.output("units", names)
    for u in dict.fromkeys([names[0], names[-1]]):
        ctx.poll("conversion", "conversion.getUom", path={"unit": u}, timeout_s=p["timeout_s"], label=f"unit {u}")
    ctx.poll("conversion", "conversion.getUnitsByCategory", path={"category": category}, timeout_s=p["timeout_s"], label="category units",
             until=lambda o: o.status == 200 and set(names) <= _unit_names(o.data))


def _unit_names(data: Any) -> set[str]:
    items = data.get("units") if isinstance(data, dict) else data
    return {str(i.get("name")) for i in items or [] if isinstance(i, dict)}


def _conversion_items(data: Any) -> list[dict[str, Any]]:
    items = data.get("conversions") if isinstance(data, dict) else data
    return [i for i in items or [] if isinstance(i, dict)]


def _pair(origin: str, target: str) -> dict[str, Any]:
    return {"key": {"origin": origin, "target": target}}


def _upsert_unit_conversion(ctx: ToolContext) -> None:
    p = ctx.params
    _privileged(ctx)
    origin, target = p["origin"], p["target"]
    ctx.require("unit", origin)
    ctx.require("unit", target)
    body = {"conversions": [{**_pair(origin, target), "effective": p["effective"],
                             "operations": [{"operation": p["operation"],
                                             "fraction": {"numerator": p["numerator"], "denominator": p["denominator"]}}]}]}
    out = must(ctx, ctx.call("conversion.upsert", body=body, expect=(200,)), "upsert unit conversion")
    _item_errors(ctx, out, "conversions")
    ctx.created("unit_conversion", f"{origin}/{target}", out, parent={"kind": "unit", "name": origin},
                cleanup=("delete_unit_conversion", {"origin": origin, "target": target, "effective": p["effective"]}))
    ctx.output("conversion", f"{origin}/{target}")
    ctx.poll("conversion", "conversion.fetch", body={"conversions": [_pair(origin, target)]}, timeout_s=p["timeout_s"],
             label="conversion", until=lambda o: o.status == 200 and any(not i.get("error") for i in _conversion_items(o.data)))


def _fetch_unit_conversions(ctx: ToolContext) -> None:
    p = ctx.params
    pairs = []
    for item in p["pairs"]:
        origin, sep, target = str(item).partition("/")
        if not sep or not origin or not target:
            raise ToolError(f"fetch_unit_conversions: pair {item!r} must be ORIGIN/TARGET.")
        pairs.append((origin, target))
    out = must(ctx, ctx.call("conversion.fetch", body={"conversions": [_pair(o, t) for o, t in pairs]}, expect=(200,)),
               "fetch unit conversions")
    if out.dry:
        return
    found = {f"{(i.get('key') or {}).get('origin')}/{(i.get('key') or {}).get('target')}": i for i in _conversion_items(out.data)}
    ctx.output("conversions", {k: ("error" if v.get("error") else v.get("operations")) for k, v in found.items()})
    if p["expect_found"]:
        for o, t in pairs:
            item = found.get(f"{o}/{t}")
            ctx.check(f"conversion:{o}/{t}", bool(item) and not item.get("error"),
                      "found" if item and not item.get("error") else f"not found: {item.get('error') if item else 'absent'}")


def _delete_unit_conversion(ctx: ToolContext) -> None:
    """POST /unit/conversion/delete for a conversion this session created, sent once (the answer has no operations:
    verified-behavior conversion-unit-delete-response-no-operations), then fetch until it no longer resolves."""
    p = ctx.params
    origin, target = p["origin"], p["target"]
    ctx.require("unit_conversion", f"{origin}/{target}", delete=True)
    out = must(ctx, ctx.call("conversion.delete", body={"conversions": [{**_pair(origin, target), "effective": p["effective"]}]},
                             expect=(200,), once=True), "delete unit conversion")
    _item_errors(ctx, out, "conversions")
    gone = ctx.poll("conversion", "conversion.fetch", body={"conversions": [_pair(origin, target)]}, timeout_s=p["timeout_s"],
                    label="gone", soft=True, until=lambda o: o.status == 200 and all(i.get("error") for i in _conversion_items(o.data)))
    ctx.deleted("unit_conversion", f"{origin}/{target}", out, gone=None if not ctx.live else bool(gone and gone.ok),
                parent={"kind": "unit", "name": origin})


def _delete_unit(ctx: ToolContext) -> None:
    p = ctx.params
    unit = p["unit"]
    ctx.require("unit", unit, delete=True)
    out = must(ctx, ctx.call("conversion.deleteUom", path={"unit": unit}, expect=(200, 204), once=True), "delete unit")
    gone = ctx.poll("conversion", "conversion.getUom", path={"unit": unit}, until=lambda o: o.status == 404,
                    timeout_s=p["timeout_s"], label="gone", soft=True)
    ctx.deleted("unit", unit, out, gone=None if not ctx.live else bool(gone and gone.ok))


def _delete_unit_category(ctx: ToolContext) -> None:
    p = ctx.params
    category = p["category"]
    ctx.require("unit_category", category, delete=True)
    out = must(ctx, ctx.call("conversion.deleteCategory", path={"category": category}, expect=(204,), once=True),
               "delete unit category")
    gone = ctx.poll("conversion", "conversion.getCategory", path={"category": category}, until=lambda o: o.status == 404,
                    timeout_s=p["timeout_s"], label="gone", soft=True)
    ctx.deleted("unit_category", category, out, gone=None if not ctx.live else bool(gone and gone.ok))


def _read_units(ctx: ToolContext) -> None:
    """Read-only: a category and its units, a unit (current and legacy route), or the tenant's category and unit lists."""
    p = ctx.params
    if p["category"]:
        must(ctx, ctx.call("conversion.getCategory", path={"category": p["category"]}, expect=(200,)), "read category")
        units = must(ctx, ctx.call("conversion.getUnitsByCategory", path={"category": p["category"]}, expect=(200,)),
                     "read category units")
        if not units.dry:
            ctx.output("units", sorted(_unit_names(units.data))[:50])
    if p["unit"]:
        unit = must(ctx, ctx.call("conversion.getUom", path={"unit": p["unit"]}, expect=(200,)), "read unit")
        must(ctx, ctx.call("conversion.getUomLegacy", path={"unit": p["unit"]}, expect=(200,)), "read unit (legacy route)")
        if not unit.dry and isinstance(unit.data, dict):
            ctx.output("unit", {k: unit.data.get(k) for k in ("name", "category") if k in unit.data})
    if p["lists"]:
        cats = must(ctx, ctx.call("conversion.listCategories", expect=(200,)), "list categories")
        units = must(ctx, ctx.call("conversion.listUom", expect=(200,)), "list units")
        if not cats.dry:
            items = cats.data.get("categories") if isinstance(cats.data, dict) else cats.data
            ctx.output("categories", len(items or []))
            ctx.output("unit_count", len(_unit_names(units.data)))


TIMEOUT = Param("timeout_s", "number", "max seconds to wait until the change is visible (backoff 1, 2, 4... s)", 60.0, minimum=0, maximum=900)
GAP_NOTE = "live writes: company-p only (account gap of control-developers and rtpe-ec, 403 CONV-000403); ask the user first"
EFF = Param("effective", "string", "effective date and time of the conversion", EFFECTIVE)

TOOLS = [
    ToolSpec("upsert_unit_category", "conversion", "Create a run-tagged unit category (its default unit is named; create it "
             "with upsert_units); read it back.",
             "write-own", (Param("category", "string", "category name (must carry the run tag)", "${tag}_UC"),
                           Param("default_unit", "string", "default unit name (must carry the run tag)", "${tag}_UA"), TIMEOUT),
             _upsert_unit_category, produces=("unit_category",), cleanup="delete_unit_category",
             operations=("conversion.upsertCategory", "conversion.getCategory"), types=("e2e", "functional"), notes=GAP_NOTE),
    ToolSpec("upsert_units", "conversion", "Create run-tagged units in a unit category of this session; read each back and "
             "the category's units.",
             "write-own", (Param("category", "string", "unit category (ledger)"),
                           Param("units", "array", "unit names (must carry the run tag)", ["${tag}_UA", "${tag}_UB"], items="string"),
                           TIMEOUT),
             _upsert_units, requires=("unit_category",), produces=("unit",), cleanup="delete_unit",
             operations=("conversion.upsertUom", "conversion.getUom", "conversion.getUnitsByCategory"), types=("e2e", "functional"),
             notes=GAP_NOTE),
    ToolSpec("upsert_unit_conversion", "conversion", "Create a unit conversion between two units of this session (one "
             "operation with a fraction) and fetch it until it resolves.",
             "write-own", (Param("origin", "string", "origin unit (ledger)"), Param("target", "string", "target unit (ledger)"),
                           Param("operation", "string", "operation (spec Adjustment.operation)", "MULTIPLY", enum=("MULTIPLY", "ADD")),
                           Param("numerator", "integer", "fraction numerator", 1, minimum=1),
                           Param("denominator", "integer", "fraction denominator", 100, minimum=1), EFF, TIMEOUT),
             _upsert_unit_conversion, requires=("unit",), produces=("unit_conversion",), cleanup="delete_unit_conversion",
             operations=("conversion.upsert", "conversion.fetch"), types=("e2e", "functional"), notes=GAP_NOTE),
    ToolSpec("fetch_unit_conversions", "conversion", "Read-only: fetch unit conversions for ORIGIN/TARGET pairs.",
             "read", (Param("pairs", "array", "pairs 'ORIGIN/TARGET'", items="string"),
                      Param("expect_found", "boolean", "check every pair resolves without an item error", True)),
             _fetch_unit_conversions, requires=("unit_conversion",), operations=("conversion.fetch",),
             types=("functional", "e2e", "smoke")),
    ToolSpec("delete_unit_conversion", "conversion", "Delete a unit conversion this session created (POST delete, sent once) "
             "and fetch until it no longer resolves.",
             "write-own", (Param("origin", "string", "origin unit"), Param("target", "string", "target unit"), EFF, TIMEOUT),
             _delete_unit_conversion, requires=("unit_conversion",), operations=("conversion.delete", "conversion.fetch"),
             types=("e2e", "functional"), notes="verified-behavior conversion-unit-delete-response-no-operations"),
    ToolSpec("delete_unit", "conversion", "Delete a unit this session created (sent once) and read until 404.",
             "write-own", (Param("unit", "string", "unit name (ledger)"), TIMEOUT), _delete_unit, requires=("unit",),
             operations=("conversion.deleteUom", "conversion.getUom"), types=("e2e", "functional")),
    ToolSpec("delete_unit_category", "conversion", "Delete a unit category this session created (sent once) and read until 404.",
             "write-own", (Param("category", "string", "unit category (ledger)"), TIMEOUT), _delete_unit_category,
             requires=("unit_category",), operations=("conversion.deleteCategory", "conversion.getCategory"),
             types=("e2e", "functional")),
    ToolSpec("read_units", "conversion", "Read-only: a unit category and its units, a unit (current and legacy route), or "
             "the tenant's category and unit lists.",
             "read", (Param("category", "string", "category name", None), Param("unit", "string", "unit name", None),
                      Param("lists", "boolean", "also read the category and unit lists", False)),
             _read_units, operations=("conversion.getCategory", "conversion.getUnitsByCategory", "conversion.getUom",
                                      "conversion.getUomLegacy", "conversion.listCategories", "conversion.listUom"),
             types=("functional", "smoke", "e2e")),
]
