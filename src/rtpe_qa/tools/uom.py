"""UoM tools: categories and units (/pop/uom), product UoMs, and the tenant's product dimension (conversion
/configure/unit/product-dimension, tenant-wide: EC accounts in qa2 only, snapshot first and restore at the end, D2).

Flow, as the Playwright suite runs it (tests/api/e2e: load-prod-uoms-data, verify-prod-uom, delete-uom-data): a dimension
whose node names are the product ids -> PUT the product dimension (text/plain, its name) -> UoM category and units ->
product UoMs (product, source unit, target unit, factor) -> resolve -> delete. Standard UoMs are never imported (the
import creates untagged categories such as Volume and Mass).

Observed (qa2 2026-11-28): CreateUomCategory answers 500 in RTPE-EC (with and without a product dimension) and CompanyP,
and hangs past 30 s in RTPE-EC-2 without a product dimension (201 in 0.8 s with one); the product search answers 400
PRODUCT_DIMENSION_NOT_CONFIGURED without one; BatchDeleteUom answers 500 with the documented body in three tenants, and
deleting the category removes its units. uom sees a new product dimension after 4-34 s.
"""

from __future__ import annotations

from typing import Any

from .common import must, names_from
from .core import Param, ToolContext, ToolError, ToolSpec

SETTING = "product-dimension"  # the D2 snapshot key (catalog/generic-client.yaml ec_tenant_wide)
ROUNDING = ("UP", "DOWN", "CEILING", "FLOOR", "HALF_UP", "HALF_DOWN", "HALF_EVEN")


def _items(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, dict):
        for key in ("productUoms", "data", "items"):
            if isinstance(data.get(key), list):
                return [i for i in data[key] if isinstance(i, dict)]
    return [i for i in data if isinstance(i, dict)] if isinstance(data, list) else []


def _key(item: dict[str, Any]) -> tuple[str, str, str]:
    product = item.get("productId", item.get("productName", item.get("product")))
    source = item.get("sourceUomCode", item.get("sourceUom"))
    target = item.get("targetUomCode", item.get("targetUom"))
    return str(product), str(source), str(target)


def _factors(data: Any) -> dict[tuple[str, str, str], float | None]:
    out: dict[tuple[str, str, str], float | None] = {}
    for item in _items(data):
        try:
            out[_key(item)] = float(item.get("conversionFactor"))
        except (TypeError, ValueError):
            out[_key(item)] = None
    return out


def _split(item: str) -> tuple[str, str, str]:
    product, sep1, rest = str(item).partition("|")
    source, sep2, target = rest.partition("|")
    if not (sep1 and sep2 and product and source and target):
        raise ToolError(f"product UoM {item!r} must be 'PRODUCT|SOURCE|TARGET'.")
    return product, source, target


def _names(data: Any) -> list[str]:
    return [str(i.get("name")) for i in _items(data) if i.get("name") is not None]


# ------------------------------------------------------------------------------------------------ categories and units

def _create_uom_category(ctx: ToolContext) -> None:
    p = ctx.params
    cat, base = p["category"], p["base_uom"]
    body = {"categoryId": cat, "categoryDescription": p["description"] or cat, "precision": p["precision"],
            "roundingMode": p["rounding"], "baseUom": {"uomCode": base, "uomDescription": base}}
    out = must(ctx, ctx.call("uom.CreateUomCategory", body=body, expect=(201,)), "create UoM category")
    ctx.created("uom_category", cat, out, cleanup=("delete_uom_category", {"category": cat}),
                delete={"call": "uom.DeleteCategory", "path": {"categoryId": cat}})
    ctx.created("uom_unit", base, out, parent={"kind": "uom_category", "name": cat})  # removed with its category
    ctx.output("category", cat)
    ctx.output("base_uom", base)
    ctx.poll("uom", "uom.GetUomCategoryById", path={"categoryId": cat}, timeout_s=p["timeout_s"])


def _create_uom_units(ctx: ToolContext) -> None:
    p = ctx.params
    cat = p["category"]
    ctx.require("uom_category", cat)
    codes = names_from(ctx, p["codes"], p["count"], p["prefix"], p["start"])
    factors = [float(f) for f in p["factors"]] if p["factors"] else [float(i + 2) for i in range(len(codes))]
    if len(factors) != len(codes):
        raise ToolError("create_uom_units: one factor per unit.")
    for code, factor in zip(codes, factors):
        out = must(ctx, ctx.call("uom.CreateUom", body={"categoryId": cat, "uomDescription": code, "conversionFactor": factor,
                                                        "uomCode": code}, expect=(201,), label=f"create_uom:{code}"),
                   f"create UoM {code}")
        ctx.created("uom_unit", code, out, parent={"kind": "uom_category", "name": cat})  # removed with its category
    ctx.output("category", cat)
    ctx.output("units", codes)
    for code in dict.fromkeys([codes[0], codes[-1]]):
        ctx.poll("uom", "uom.GetUomById", path={"uomCode": code}, timeout_s=p["timeout_s"], label=f"unit {code}")


def _read_uom(ctx: ToolContext) -> None:
    p = ctx.params
    if bool(p["unit"]) == bool(p["category"]):
        raise ToolError("read_uom: give unit or category.")
    if p["unit"]:
        out = must(ctx, ctx.call("uom.GetUomById", path={"uomCode": p["unit"]}, expect=tuple(p["expect_status"])), "read unit")
    else:
        out = must(ctx, ctx.call("uom.GetUomCategoryById", path={"categoryId": p["category"]}, expect=tuple(p["expect_status"])),
                   "read category")
    if not out.dry:
        ctx.output("status", out.status)
        if isinstance(out.data, dict):
            keep = ("uomCode", "categoryId", "conversionFactor", "precision", "roundingMode", "uomDescription", "categoryDescription")
            ctx.output("object", {k: out.data.get(k) for k in keep if k in out.data})


def _delete_uom_units(ctx: ToolContext) -> None:
    """One BatchDeleteUom (sent once) with the documented body, then read each unit until 404 (soft)."""
    p = ctx.params
    codes = [str(c) for c in p["codes"]]
    recs = [ctx.require("uom_unit", code, delete=True) for code in codes]
    out = ctx.call("uom.BatchDeleteUom", body={"uom": codes}, expect=(204,), once=True)
    if not out.dry:
        ctx.output("delete_status", out.status)
        ctx.output("delete_ms", round(out.elapsed_ms))
        ctx.check("delete:2xx", out.ok, f"BatchDeleteUom answered {out.status}"
                  + (f" ({out.request_id or out.error_id})" if (out.request_id or out.error_id) else "")
                  + (f" | {out.body[:160]}" if not out.ok else ""))
    for code, rec in zip(codes, recs):
        gone = ctx.poll("uom", "uom.GetUomById", path={"uomCode": code}, until=lambda o: o.status == 404,
                        timeout_s=p["timeout_s"], label=f"gone {code}", soft=True)
        ctx.deleted("uom_unit", code, out, gone=None if not ctx.live else bool(out.ok and gone and gone.ok), parent=rec.get("parent"))


def _delete_uom_category(ctx: ToolContext) -> None:
    """Delete a category this session created (sent once); its units go with it (verified qa2 2026-11-28)."""
    p = ctx.params
    cat = p["category"]
    ctx.require("uom_category", cat, delete=True)
    out = must(ctx, ctx.call("uom.DeleteCategory", path={"categoryId": cat}, expect=(204,), once=True), "delete UoM category")
    gone = ctx.poll("uom", "uom.GetUomCategoryById", path={"categoryId": cat}, until=lambda o: o.status == 404,
                    timeout_s=p["timeout_s"], label="gone", soft=True)
    ctx.deleted("uom_category", cat, out, gone=None if not ctx.live else bool(gone and gone.ok))
    ledger = ctx.session.ledger()
    for rec in ledger.creates():
        if rec.get("kind") == "uom_unit" and (rec.get("parent") or {}).get("name") == cat and not ledger.attempted(rec):
            unit = ctx.poll("uom", "uom.GetUomById", path={"uomCode": rec["name"]}, until=lambda o: o.status == 404,
                            timeout_s=p["timeout_s"], label=f"unit gone {rec['name']}", soft=True)
            ctx.deleted("uom_unit", rec["name"], out, gone=None if not ctx.live else bool(unit and unit.ok),
                        parent={"kind": "uom_category", "name": cat})


def _same_number(a: Any, b: Any) -> bool:
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return False


def _update_uom(ctx: ToolContext) -> None:
    """PATCH a category or a unit this session created (UomPatchRequest, the bodies lifecycle uom-units verified) and read
    until the change shows."""
    p = ctx.params
    if bool(p["unit"]) == bool(p["category"]):
        raise ToolError("update_uom: give unit or category.")
    if p["category"]:
        cat = p["category"]
        ctx.require("uom_category", cat)
        body = {"categoryDescription": p["description"] or f"{cat} updated", "precision": p["precision"],
                "roundingMode": p["rounding"]}
        must(ctx, ctx.call("uom.UpdateUomCategory", path={"categoryId": cat}, body=body, expect=(200,)), "update UoM category")
        want = body["categoryDescription"]
        ctx.poll("uom", "uom.GetUomCategoryById", path={"categoryId": cat}, timeout_s=p["timeout_s"], label="updated",
                 until=lambda o: o.status == 200 and (o.data or {}).get("categoryDescription", want) == want)
        ctx.output("category", {"categoryId": cat, **body})
        return
    code = p["unit"]
    rec = ctx.require("uom_unit", code)
    cat = (rec.get("parent") or {}).get("name")
    body = {"categoryId": cat, "uomDescription": p["description"] or f"{code} updated", "conversionFactor": p["factor"]}
    must(ctx, ctx.call("uom.UpdateUom", path={"uomCode": code}, body=body, expect=(200,)), "update UoM unit")
    ctx.poll("uom", "uom.GetUomById", path={"uomCode": code}, timeout_s=p["timeout_s"], label="updated",
             until=lambda o: o.status == 200 and _same_number((o.data or {}).get("conversionFactor"), p["factor"]))
    ctx.output("unit", {"uomCode": code, **body})


# ------------------------------------------------------------------------------------------------ product dimension (D2)

def _read_product_dimension(ctx: ToolContext) -> None:
    out = must(ctx, ctx.call("conversion.getProductDim", expect=(200, 404)), "read product dimension")
    if not out.dry:
        ctx.output("configured", out.status == 200)
        ctx.output("name_length", out.size if out.status == 200 else None)  # the text body is withheld (redact_body)
        if out.status == 404:
            ctx.output("error_id", out.error_id)


def _configure_product_dimension(ctx: ToolContext) -> None:
    """Snapshot (GET), then PUT this session's dimension as the tenant's product dimension; the restore is registered as
    the session's cleanup. A tenant that already has one is refused: its value cannot be read back (the text body is
    withheld), so it could not be restored."""
    p = ctx.params
    dim = p["dimension"]
    ctx.require("dimension", dim)
    before = must(ctx, ctx.call("conversion.getProductDim", expect=(200, 404), label="snapshot"), "snapshot product dimension")
    if not before.dry and before.status == 200:
        raise ToolError("configure_product_dimension: the tenant already has a product dimension; it cannot be read back "
                        "(text body withheld), so it could not be restored (D2 needs a snapshot and a restore). Refused.")
    ctx.snapshot(SETTING, None, before)
    out = must(ctx, ctx.call("conversion.putProductDim", body=dim, expect=(204,), once=True), "configure product dimension")
    ctx.created("product_dimension_setting", dim, out, cleanup=("restore_product_dimension", {"dimension": dim, "previous": None}),
                extra={"previous": None})
    ctx.output("product_dimension", dim)
    ctx.output("previous", None)
    ctx.poll("conversion", "conversion.getProductDim", timeout_s=p["timeout_s"], label="configured",
             until=lambda o: o.status == 200 and o.size == len(dim.encode("utf-8")))
    if p["probe_product"]:
        probe = p["probe_product"]
        ctx.poll("uom", "uom.SearchProduct", query={"q": probe}, timeout_s=p["timeout_s"], label=f"product {probe}",
                 until=lambda o: o.status == 200 and probe in _names(o.data))


def _restore_product_dimension(ctx: ToolContext) -> None:
    """Undo configure_product_dimension: DELETE the setting when the snapshot had none (sent once), else PUT the
    previous value; then read until restored."""
    p = ctx.params
    dim, previous = p["dimension"], p["previous"]
    ctx.require("product_dimension_setting", dim, delete=True)
    if previous:
        out = ctx.call("conversion.putProductDim", body=previous, expect=(204,), once=True, label="restore previous")
        restored = lambda o: o.status == 200 and o.size == len(str(previous).encode("utf-8"))  # noqa: E731
    else:
        out = ctx.call("conversion.deleteProductDim", expect=(204,), once=True, label="restore none")
        restored = lambda o: o.status == 404  # noqa: E731
    if not out.dry:
        ctx.check("restore:2xx", out.ok, f"restore answered {out.status}" + (f" ({out.error_id})" if out.error_id else ""))
    back = ctx.poll("conversion", "conversion.getProductDim", until=restored, timeout_s=p["timeout_s"], label="restored")
    if not previous:
        ctx.poll("uom", "uom.SearchProduct", until=lambda o: o.status == 400, timeout_s=p["timeout_s"],
                 label="uom sees none", soft=True)
    ctx.deleted("product_dimension_setting", dim, out, gone=None if not ctx.live else bool(out.ok and back and back.ok))
    ctx.output("restored_to", previous)


def _invalidate_cache(ctx: ToolContext) -> None:
    op = {"conversion": "conversion.deleteVersion", "dimension": "dimension.clearCache"}[ctx.params["service"]]
    out = must(ctx, ctx.call(op, expect=(200, 202, 204), once=True), f"invalidate {ctx.params['service']} cache")
    if not out.dry:
        ctx.output("status", out.status)


# ------------------------------------------------------------------------------------------------ product UoMs

def _own_products(ctx: ToolContext, products: list[str]) -> None:
    """Products must be nodes this session created, in the product dimension this session configured."""
    ledger = ctx.session.ledger()
    setting = next((r for r in reversed(ledger.creates()) if r.get("kind") == "product_dimension_setting"
                    and not ledger.attempted(r)), None)
    if setting is None:
        raise ToolError(f"{ctx.spec.name}: this session has not configured a product dimension (configure_product_dimension "
                        "on an EC account): product UoMs are written only for the session's own products.")
    dim = setting["name"]
    nodes = {n for r in ledger.creates() if r.get("kind") == "nodes" and (r.get("parent") or {}).get("name") == dim
             for n in r.get("names") or []}
    missing = [x for x in products if x not in nodes]
    if missing:
        raise ToolError(f"{ctx.spec.name}: {', '.join(missing)} are not nodes this session added to {dim} (add_nodes first).")


def _body(product: str, source: str, target: str, factor: float, rounding: str, precision: float) -> dict[str, Any]:
    return {"productId": product, "sourceUomCode": source, "targetUomCode": target, "conversionFactor": factor,
            "roundingMode": rounding, "precision": precision}


def _create_product_uoms(ctx: ToolContext) -> None:
    p = ctx.params
    products, source, targets = [str(x) for x in p["products"]], p["source_uom"], [str(t) for t in p["target_uoms"]]
    _own_products(ctx, products)
    for code in [source, *targets]:
        ctx.require("uom_unit", code)
    factors = [float(f) for f in p["factors"]] if p["factors"] else [float(i + 2) for i in range(len(targets))]
    if len(factors) != len(targets):
        raise ToolError("create_product_uoms: one factor per target unit.")
    made = []
    for product in products:
        for target, factor in zip(targets, factors):
            out = must(ctx, ctx.call("uom.CreateProductUom", body=_body(product, source, target, factor, p["rounding"], p["precision"]),
                                     expect=(200,), label=f"product_uom:{product}:{target}"), f"create product UoM {product}/{target}")
            name = f"{product}|{source}|{target}"
            ctx.created("product_uom", name, out, parent={"kind": "uom_unit", "name": source},
                        cleanup=("delete_product_uoms", {"items": [name]}), extra={"factor": factor})
            made.append((product, source, target, factor))
    ctx.output("product_uoms", [f"{a}|{b}|{c}={f:g}" for a, b, c, f in made])
    want = {(a, b, c): f for a, b, c, f in made}
    ctx.poll("uom", "uom.ResolveProductUom", body={"productNames": products}, timeout_s=p["timeout_s"], label="resolve",
             until=lambda o: o.status == 200 and all(_factors(o.data).get(k) == f for k, f in want.items()))


def _update_product_uom(ctx: ToolContext) -> None:
    p = ctx.params
    product, source, target = _split(p["item"])
    ctx.require("product_uom", p["item"])
    out = must(ctx, ctx.call("uom.UpdateProductUom", body=_body(product, source, target, p["factor"], p["rounding"], p["precision"]),
                             expect=(200,)), "update product UoM")
    if not out.dry:
        ctx.output("status", out.status)
    ctx.poll("uom", "uom.ResolveProductUom", body={"productNames": [product]}, timeout_s=p["timeout_s"], label="updated",
             until=lambda o: o.status == 200 and _factors(o.data).get((product, source, target)) == float(p["factor"]))


def _resolve_product_uoms(ctx: ToolContext) -> None:
    p = ctx.params
    out = must(ctx, ctx.call("uom.ResolveProductUom", body={"productNames": [str(x) for x in p["products"]]}, expect=(200,)),
               "resolve product UoMs")
    if out.dry:
        return
    got = _factors(out.data)
    ctx.output("product_uoms", {"|".join(k): v for k, v in sorted(got.items())})
    ctx.output("count", len(got))
    for item, want in (p["expected"] or {}).items():
        key = _split(item)
        ctx.check(f"factor:{item}", got.get(key) == (None if want is None else float(want)), f"got {got.get(key)}, expected {want}")


def _search_products(ctx: ToolContext) -> None:
    p = ctx.params
    query = {"q": p["q"]} if p["q"] else None
    out = must(ctx, ctx.call("uom.SearchProduct", query=query, expect=tuple(p["expect_status"])), "search products")
    if out.dry:
        return
    names = _names(out.data)
    ctx.output("status", out.status)
    ctx.output("hits", len(names))
    ctx.output("names", names[:50])
    if p["expect_min"] is not None:
        ctx.check("search:min_hits", len(names) >= p["expect_min"], f"{len(names)} hits, expected at least {p['expect_min']}")


def _delete_product_uoms(ctx: ToolContext) -> None:
    p = ctx.params
    items = [str(i) for i in p["items"]]
    keys = [_split(i) for i in items]
    for item in items:
        ctx.require("product_uom", item, delete=True)
    body = [{"productId": a, "sourceUomCode": b, "targetUomCode": c} for a, b, c in keys]
    out = ctx.call("uom.BatchDeleteProductUom", body=body, expect=(204,), once=True)
    if not out.dry:
        ctx.output("delete_status", out.status)
        ctx.check("delete:2xx", out.ok, f"BatchDeleteProductUom answered {out.status}"
                  + (f" ({out.request_id or out.error_id})" if (out.request_id or out.error_id) else ""))
    products = sorted({a for a, _, _ in keys})
    gone = ctx.poll("uom", "uom.ResolveProductUom", body={"productNames": products}, timeout_s=p["timeout_s"], label="gone",
                    soft=True, until=lambda o: o.status == 200 and not set(keys) & set(_factors(o.data)))
    for item, (_, source, _) in zip(items, keys):
        ctx.deleted("product_uom", item, out, gone=None if not ctx.live else bool(out.ok and gone and gone.ok),
                    parent={"kind": "uom_unit", "name": source})


TIMEOUT = Param("timeout_s", "number", "max seconds to wait until the change is visible (backoff 1, 2, 4... s)", 60.0, minimum=0, maximum=900)
ROUND = Param("rounding", "string", "rounding mode", "HALF_UP", enum=ROUNDING)
STATUSES = Param("expect_status", "array", "accepted statuses", [200], items="integer")

TOOLS = [
    ToolSpec("create_uom_category", "uom", "Create a UoM category with its base unit, named with the run tag (fails in some "
             "tenants: 500 in RTPE-EC and CompanyP; in RTPE-EC-2 it hangs without a product dimension).",
             "write-own", (Param("category", "string", "category id (must carry the run tag)", "${tag}_CAT"),
                           Param("base_uom", "string", "base unit code (must carry the run tag)", "${tag}_BASE"),
                           Param("description", "string", "description (default: the id)", None),
                           Param("precision", "integer", "precision", 1, minimum=0), ROUND, TIMEOUT),
             _create_uom_category, produces=("uom_category", "uom_unit"), cleanup="delete_uom_category",
             operations=("uom.CreateUomCategory", "uom.GetUomCategoryById"), types=("e2e", "functional"),
             notes="verified-behavior uom-create-category-500-companyp (RTPE-EC 500 with and without a product dimension)"),
    ToolSpec("create_uom_units", "uom", "Create n units in a category of this session (named <prefix><n>).",
             "write-own", (Param("category", "string", "category id (ledger)"),
                           Param("codes", "array", "explicit unit codes (must carry the run tag)", None, items="string"),
                           Param("count", "integer", "or: how many", None, minimum=1, maximum=500),
                           Param("prefix", "string", "unit code prefix", "${tag}_U"), Param("start", "integer", "first number", 1, minimum=0),
                           Param("factors", "array", "conversion factor per unit (default 2, 3, ...)", None, items="number"), TIMEOUT),
             _create_uom_units, requires=("uom_category",), produces=("uom_unit",), cleanup="delete_uom_category",
             operations=("uom.CreateUom", "uom.GetUomById"), types=("e2e", "functional")),
    ToolSpec("read_uom", "uom", "Read one unit or one category (any: reading is fine).",
             "read", (Param("unit", "string", "unit code", None), Param("category", "string", "category id", None), STATUSES),
             _read_uom, operations=("uom.GetUomById", "uom.GetUomCategoryById"), types=("functional", "smoke", "e2e")),
    ToolSpec("delete_uom_units", "uom", "Batch-delete units of this session (one request with the documented body, sent "
             "once) and read each until 404.",
             "write-own", (Param("codes", "array", "unit codes (ledger)", items="string"), TIMEOUT),
             _delete_uom_units, requires=("uom_unit",), operations=("uom.BatchDeleteUom", "uom.GetUomById"),
             types=("e2e", "functional"), notes="verified-behavior uom-batch-delete-500"),
    ToolSpec("delete_uom_category", "uom", "Delete a category of this session (sent once); its units go with it.",
             "write-own", (Param("category", "string", "category id (ledger)"), TIMEOUT),
             _delete_uom_category, requires=("uom_category",),
             operations=("uom.DeleteCategory", "uom.GetUomCategoryById", "uom.GetUomById"), types=("e2e", "functional")),
    ToolSpec("update_uom", "uom", "Update (PATCH) a category or a unit this session created: the category's description, "
             "precision and rounding, or the unit's description and conversion factor; read until it shows.",
             "write-own", (Param("category", "string", "category id (ledger)", None),
                           Param("unit", "string", "or: unit code (ledger)", None),
                           Param("description", "string", "new description (default: '<id> updated')", None),
                           Param("precision", "integer", "category precision", 2, minimum=0), ROUND,
                           Param("factor", "number", "unit conversion factor", 3.0), TIMEOUT),
             _update_uom, requires=("uom_category",),
             operations=("uom.UpdateUomCategory", "uom.GetUomCategoryById", "uom.UpdateUom", "uom.GetUomById"),
             types=("e2e", "functional")),
    ToolSpec("read_product_dimension", "conversion", "Read-only: is a product dimension configured for the tenant (200) or "
             "not (404 CONV-001400)? The name itself is withheld (text body).",
             "read", (), _read_product_dimension, operations=("conversion.getProductDim",), types=("functional", "smoke")),
    ToolSpec("configure_product_dimension", "conversion", "Tenant-wide (EC accounts in qa2): snapshot, then make a dimension "
             "of this session the product dimension; the restore is the session's cleanup. Refused when one is configured.",
             "tenant-wide", (Param("dimension", "string", "dimension of this session (its node names are the product ids)"),
                             Param("probe_product", "string", "a product (node name) to wait for in the uom product search", None),
                             TIMEOUT),
             _configure_product_dimension, requires=("dimension", "nodes"), produces=("product_dimension_setting",),
             cleanup="restore_product_dimension", ec_only=True,
             operations=("conversion.getProductDim", "conversion.putProductDim", "uom.SearchProduct"), types=("e2e", "functional")),
    ToolSpec("restore_product_dimension", "conversion", "Tenant-wide (EC accounts in qa2): restore the snapshot of "
             "configure_product_dimension (DELETE when there was none), then read until restored.",
             "tenant-wide", (Param("dimension", "string", "the dimension this session configured (ledger)"),
                             Param("previous", "string", "the snapshot value (none: delete the setting)", None), TIMEOUT),
             _restore_product_dimension, requires=("product_dimension_setting",), ec_only=True,
             operations=("conversion.deleteProductDim", "conversion.putProductDim", "conversion.getProductDim", "uom.SearchProduct"),
             types=("e2e", "functional")),
    ToolSpec("invalidate_cache", "all", "Tenant-wide (EC accounts in qa2): clear the conversion cache (DELETE "
             "/configure/cache) or the dimension cache (DELETE /dimensions/cache) when a change does not propagate. uom has "
             "no cache route (its /configure/cache answers 404: uom-spec-lists-conversion-endpoints).",
             "tenant-wide", (Param("service", "string", "service", enum=("conversion", "dimension")),),
             _invalidate_cache, ec_only=True, operations=("conversion.deleteVersion", "dimension.clearCache"),
             types=("functional",)),
    ToolSpec("create_product_uoms", "uom", "Create product UoMs (product x target unit, from one source unit) for products "
             "of the product dimension this session configured, then resolve until visible.",
             "write-own", (Param("products", "array", "product ids = node names this session added", items="string"),
                           Param("source_uom", "string", "source unit (ledger)"),
                           Param("target_uoms", "array", "target units (ledger)", items="string"),
                           Param("factors", "array", "factor per target unit (default 2, 3, ...)", None, items="number"),
                           ROUND, Param("precision", "number", "precision", 1.0, minimum=0), TIMEOUT),
             _create_product_uoms, requires=("product_dimension_setting", "uom_unit"), produces=("product_uom",),
             cleanup="delete_product_uoms", operations=("uom.CreateProductUom", "uom.ResolveProductUom"), types=("e2e", "functional")),
    ToolSpec("update_product_uom", "uom", "Change the factor of a product UoM of this session (PATCH) and resolve until visible.",
             "write-own", (Param("item", "string", "PRODUCT|SOURCE|TARGET (ledger)"), Param("factor", "number", "new factor"),
                           ROUND, Param("precision", "number", "precision", 1.0, minimum=0), TIMEOUT),
             _update_product_uom, requires=("product_uom",), operations=("uom.UpdateProductUom", "uom.ResolveProductUom"),
             types=("e2e", "functional")),
    ToolSpec("resolve_product_uoms", "uom", "Read-only: the product UoMs of products, optionally checking factors.",
             "read", (Param("products", "array", "product ids", items="string"),
                      Param("expected", "object", "expected factor per 'PRODUCT|SOURCE|TARGET' (null = absent)", None)),
             _resolve_product_uoms, operations=("uom.ResolveProductUom",), types=("functional", "smoke", "e2e")),
    ToolSpec("search_products", "uom", "Read-only: search the products of the tenant's product dimension (400 when none "
             "is configured).",
             "read", (Param("q", "string", "search term", None), Param("expect_min", "integer", "minimum hits", None, minimum=0),
                      Param("expect_status", "array", "accepted statuses", [200], items="integer")),
             _search_products, operations=("uom.SearchProduct",), types=("functional", "smoke", "e2e")),
    ToolSpec("delete_product_uoms", "uom", "Batch-delete product UoMs of this session (sent once), then resolve until gone.",
             "write-own", (Param("items", "array", "PRODUCT|SOURCE|TARGET entries (ledger)", items="string"), TIMEOUT),
             _delete_product_uoms, requires=("product_uom",), operations=("uom.BatchDeleteProductUom", "uom.ResolveProductUom"),
             types=("e2e", "functional")),
]
