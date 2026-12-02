"""Conversion tools (currencies): currencies, currency pairs (conversions of one base against n quotes), currency codes,
fetches and deletes.

User decision 2026-11-27: create no more currencies (DELETE /currency/id answered 500 and the currency stayed, finding
conversion-delete-currency-500). Creating currencies is a restricted tool (rtpe_qa.tools.tenancy, catalog/approvals.yaml
restricted_tools.upsert_currency): a standing rule lifts it only where currency deletes work, rtpe-ec and rtpe-ec2 in
qa2 (user decision 2026-11-30, coordinator 2026-12-02); control-developers never creates currencies, whatever an
approval says; company-p and smoke-test only with a new approval from the user (the 2026-11-28 reproduction approval
currency-delete-500-repro is closed). Currency codes cannot be deleted: upsert_currency_code is restricted to RTPE-EC in
qa2 (user decision 2026-11-30, approval currency-codes-rtpe-ec), one permanent code per session. Every DELETE is sent
once and never retried on an answer.
Reads after a write use pros-conv-consistency (LOWEST..HIGHEST) when the tool asks for it.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any

from .common import must
from .core import Param, ToolContext, ToolError, ToolSpec

CONSISTENCY = ("LOWEST", "LOW", "NORMAL", "HIGH", "HIGHEST")
EFFECTIVE_ON = "2025-01-01T00:00"
FETCH_ON = "2026-01-01T12:00"


def _conv_headers(level: str | None) -> dict[str, str] | None:
    return {"pros-conv-consistency": level} if level else None


def _currency_body(code: str, denominator: int, rounding: str) -> dict[str, Any]:
    return {"id": code, "precision": {"numerator": 1, "denominator": denominator}, "rounding": {"mode": rounding},
            "label": {"locale": "en-US", "value": code}, "symbol": {"locale": "en-US", "left": "", "right": code[-2:].lower()},
            "source": "default"}


def _upsert_currency(ctx: ToolContext) -> None:
    p = ctx.params
    codes = [str(c) for c in p["codes"]] if p["codes"] else [f"{ctx.tag}_C{i}" for i in range(1, (p["count"] or 1) + 1)]
    headers = _conv_headers(p["consistency"])
    if len(codes) == 1 and not p["batch"]:
        out = must(ctx, ctx.call("conversion.upsertCurrencyOne", body=_currency_body(codes[0], p["denominator"], p["rounding"]),
                                 headers=headers, expect=(200, 201)), "create currency")
        outcomes = [(codes[0], out)]
    else:
        items = []
        for code in codes:
            body = _currency_body(code, p["denominator"], p["rounding"])
            body.pop("source")
            body["labels"], body["symbols"] = [body["label"]], [body["symbol"]]
            items.append(body)
        out = must(ctx, ctx.call("conversion.upsertCurrency", body={"currencies": items}, headers=headers, expect=(200,)),
                   "create currencies")
        outcomes = [(code, out) for code in codes]
    for code, out in outcomes:
        ctx.created("currency", code, out, cleanup=("delete_currency", {"code": code}),
                    delete={"call": "conversion.deleteCurrency", "path": {"id": code}})
    ctx.output("codes", codes)
    for code in dict.fromkeys([codes[0], codes[-1]]):
        ctx.poll("conversion", "conversion.currencyOne", path={"id": code}, headers=_conv_headers("HIGHEST"),
                 timeout_s=p["timeout_s"], label=f"currency {code}")


def _read_currency(ctx: ToolContext) -> None:
    p = ctx.params
    if p["what"] == "code":
        out = must(ctx, ctx.call("conversion.currencyCodeOne", path={"code": p["code"]}, headers=_conv_headers(p["consistency"]),
                                 expect=tuple(p["expect_status"])), "read currency code")
        keep = ("code", "currency", "precision", "rounding")
    else:
        out = must(ctx, ctx.call("conversion.currencyOne", path={"id": p["code"]}, headers=_conv_headers(p["consistency"]),
                                 expect=tuple(p["expect_status"])), "read currency")
        keep = ("id", "precision", "rounding")
    if not out.dry:
        ctx.output("status", out.status)
        if isinstance(out.data, dict):
            ctx.output(p["what"], {k: out.data.get(k) for k in keep if k in out.data})


CODE_RULE = "currency-code-per-run"  # catalog/leftovers.yaml permanent.rules


def _upsert_currency_code(ctx: ToolContext) -> None:
    """The session's one currency code, <tag>_K, for a currency this session created (POST /currency/code/upsert, the body
    lifecycle conversion-currency-codes verified on RTPE-EC), read back. No API deletes a code (finding
    conversion-currency-code-undeletable): it stays, and the leftover check reports it as an accepted permanent
    leftover (user decision 2026-11-30, restated 2026-12-01: RTPE-EC in qa2 only, one code per run, never in a loop)."""
    p = ctx.params
    currency, code = p["currency"], f"{ctx.tag}_K"
    ctx.require("currency", currency)
    if any(r.get("kind") == "currency_code" for r in ctx.session.ledger().creates()):
        raise ToolError("upsert_currency_code: this session already created its one currency code (a code cannot be "
                        "deleted: one per run, user decision 2026-11-30).")
    body = {"codes": [{"code": code, "currency": currency, "label": {"locale": "en-US", "value": code},
                       "labels": [{"locale": "en-US", "value": code}],
                       "precision": {"numerator": 1, "denominator": p["denominator"]}, "rounding": {"mode": p["rounding"]}}]}
    out = must(ctx, ctx.call("conversion.upsertCurrencyCode", body=body, expect=(200,)), "create currency code")
    ctx.created("currency_code", code, out, parent={"kind": "currency", "name": currency}, extra={"permanent": CODE_RULE})
    ctx.output("code", code)
    ctx.note(f"{code} stays: no API deletes a currency code (conversion-currency-code-undeletable); the leftover check "
             f"reports it as an accepted permanent leftover (rule {CODE_RULE})")
    ctx.poll("conversion", "conversion.currencyCodeOne", path={"code": code}, timeout_s=p["timeout_s"], label="code",
             until=lambda o: o.status == 200 and (o.data or {}).get("currency") == currency)


def _delete_currency(ctx: ToolContext) -> None:
    """DELETE once (whatever it answers), then read until 404: the reproduction of conversion-delete-currency-500
    records the status, the latency and the error id of that single DELETE."""
    p = ctx.params
    code = p["code"]
    ctx.require("currency", code, delete=True)
    out = ctx.call("conversion.deleteCurrency", path={"id": code}, headers=_conv_headers(p["consistency"]),
                   expect=(200, 204), once=True)
    if not out.dry:
        ctx.output("delete_status", out.status)
        ctx.output("delete_ms", round(out.elapsed_ms))
        ctx.output("delete_error_id", out.error_id)
        ctx.check("delete:2xx", out.ok, f"DELETE answered {out.status} after {out.elapsed_ms:.0f} ms"
                  + (f" (error id {out.error_id})" if out.error_id else "") + (f" | {out.body[:160]}" if not out.ok else ""))
    gone = ctx.poll("conversion", "conversion.currencyOne", path={"id": code}, headers=_conv_headers("HIGHEST"),
                    until=lambda o: o.status == 404, timeout_s=p["timeout_s"], label="gone", soft=not p["require_gone"])
    is_gone = None if not ctx.live else bool(gone and gone.ok)
    ctx.deleted("currency", code, out, gone=is_gone)
    if ctx.live:
        ctx.output("gone", is_gone)
        if not is_gone:
            ctx.note(f"{code} still exists: it is a leftover. Never retried here; the approved-cleanup flow decides "
                     "(user decisions 2026-11-27).")


def rate(value: Any) -> dict[str, int]:
    """'1/2', 0.5 or {numerator, denominator} -> {numerator, denominator}."""
    if isinstance(value, dict) and "numerator" in value and "denominator" in value:
        return {"numerator": int(value["numerator"]), "denominator": int(value["denominator"])}
    text = str(value).strip()
    if "/" in text:
        n, _, d = text.partition("/")
        frac = Fraction(int(n), int(d))
    else:
        frac = Fraction(text).limit_denominator(10 ** 6)
    if frac <= 0:
        raise ToolError(f"rate {value!r} must be positive.")
    return {"numerator": frac.numerator, "denominator": frac.denominator}


def _fetch_body(pairs: list[tuple[str, str]], on: str, source: str) -> dict[str, Any]:
    return {"conversions": [{"base": b, "quote": q, "effectiveOn": on, "source": source} for b, q in pairs]}


def _rates(data: Any) -> dict[str, dict[str, Any] | None]:
    out: dict[str, dict[str, Any] | None] = {}
    items = data.get("conversions") if isinstance(data, dict) else data if isinstance(data, list) else []
    for item in items or []:
        if isinstance(item, dict):
            out[f"{item.get('base')}/{item.get('quote')}"] = item.get("rate") if isinstance(item.get("rate"), dict) else None
    return out


def _upsert_currency_pair(ctx: ToolContext) -> None:
    p = ctx.params
    base, quotes = p["base"], [str(q) for q in p["quotes"]]
    rates = p["rates"] or ["1/2"] * len(quotes)
    if len(rates) != len(quotes):
        raise ToolError("upsert_currency_pair: one rate per quote.")
    for code in [base, *quotes]:
        ctx.require("currency", code)
    op = "conversion.deprecatedUpsertConversion" if p["deprecated"] else "conversion.upsertConversion"
    for quote, value in zip(quotes, rates):
        body = {"base": base, "quote": quote, "source": p["source"], "effectiveOn": [p["effective_on"]], "rates": [rate(value)]}
        out = must(ctx, ctx.call(op, body=body, headers=None if p["deprecated"] else _conv_headers(p["consistency"]),
                                 expect=(200, 201, 204) if p["deprecated"] else (200,), label=f"pair {base}/{quote}"),
                   f"upsert pair {base}/{quote}")
        ctx.created("conversion", f"{base}/{quote}", out, parent={"kind": "currency", "name": base},
                    cleanup=("delete_conversion", {"base": base, "quote": quote}),
                    delete={"call": "conversion.deleteConversion", "path": {"base": base, "quote": quote}})
    ctx.output("pairs", [f"{base}/{q}" for q in quotes])
    pairs = [(base, q) for q in quotes]
    ctx.poll("conversion", "conversion.conversionFetch", body=_fetch_body(pairs, FETCH_ON, p["source"]),
             headers=_conv_headers("HIGHEST"), timeout_s=p["timeout_s"], label="pairs",
             until=lambda o: o.status == 200 and all(_rates(o.data).get(f"{b}/{q}") for b, q in pairs))


def _fetch_conversions(ctx: ToolContext) -> None:
    p = ctx.params
    pairs = []
    for item in p["pairs"]:
        base, sep, quote = str(item).partition("/")
        if not sep or not base or not quote:
            raise ToolError(f"fetch_conversions: pair {item!r} must be BASE/QUOTE.")
        pairs.append((base, quote))
    op = "conversion.deprecatedConversionBatch" if p["deprecated"] else "conversion.conversionFetch"
    headers = _conv_headers(p["consistency"]) if not p["deprecated"] else None
    out = must(ctx, ctx.call(op, body=_fetch_body(pairs, p["on"], p["source"]), headers=headers, expect=(200,)), "fetch conversions")
    if out.dry:
        return
    got = _rates(out.data)
    ctx.output("rates", got)
    for key, want in (p["expected"] or {}).items():
        have = got.get(key)
        exp = rate(want)
        same = bool(have) and Fraction(int(have["numerator"]), int(have["denominator"])) == Fraction(exp["numerator"], exp["denominator"])
        ctx.check(f"rate:{key}", same, f"got {have}, expected {exp}")


def _delete_conversion(ctx: ToolContext) -> None:
    p = ctx.params
    base, quote = p["base"], p["quote"]
    ctx.require("conversion", f"{base}/{quote}", delete=True)
    out = ctx.call("conversion.deleteConversion", path={"base": base, "quote": quote}, headers=_conv_headers(p["consistency"]),
                   expect=(204,), once=True)
    if not out.dry:
        ctx.output("delete_status", out.status)
        ctx.output("delete_ms", round(out.elapsed_ms))
        ctx.check("delete:2xx", out.ok, f"DELETE answered {out.status}" + (f" (error id {out.error_id})" if out.error_id else ""))
    gone = ctx.poll("conversion", "conversion.conversionFetch", body=_fetch_body([(base, quote)], FETCH_ON, "default"),
                    headers=_conv_headers("HIGHEST"), timeout_s=p["timeout_s"], label="gone", soft=True,
                    until=lambda o: o.status in (200, 404) and not _rates(o.data).get(f"{base}/{quote}"))
    ctx.deleted("conversion", f"{base}/{quote}", out, gone=None if not ctx.live else bool(out.ok and gone and gone.ok),
                parent={"kind": "currency", "name": base})


TIMEOUT = Param("timeout_s", "number", "max seconds to wait until the change is visible (backoff 1, 2, 4... s)", 60.0, minimum=0, maximum=900)
CONS = Param("consistency", "string", "pros-conv-consistency header (default: none sent = NORMAL)", None, enum=CONSISTENCY)

TOOLS = [
    ToolSpec("upsert_currency", "conversion", "Create 1..n currencies named with the run tag (restricted: rtpe-ec and "
             "rtpe-ec2 in qa2 only, where currency deletes work; never control-developers; company-p and smoke-test only "
             "with a new approval of the user).",
             "write-own", (Param("codes", "array", "currency codes (must carry the run tag)", None, items="string"),
                           Param("count", "integer", "or: how many (<tag>_C1..n)", None, minimum=1, maximum=1000),
                           Param("batch", "boolean", "use the batch endpoint even for one currency", False),
                           Param("denominator", "integer", "precision 1/denominator", 100, minimum=1),
                           Param("rounding", "string", "rounding mode", "HALF_UP"), CONS, TIMEOUT),
             _upsert_currency, produces=("currency",), cleanup="delete_currency",
             operations=("conversion.upsertCurrencyOne", "conversion.upsertCurrency", "conversion.currencyOne"),
             component="upsert_currency", types=("e2e", "functional")),
    ToolSpec("read_currency", "conversion", "Read one currency, or one currency code (what=code) (any: reading datasets is "
             "fine).",
             "read", (Param("code", "string", "currency id, or the currency code with what=code"),
                      Param("what", "string", "currency (GET /currency/id/{id}) or code (GET /currency/code/{code})",
                            "currency", enum=("currency", "code")), CONS,
                      Param("expect_status", "array", "accepted statuses", [200], items="integer")),
             _read_currency, requires=("currency",), operations=("conversion.currencyOne", "conversion.currencyCodeOne"),
             component="read_currency", types=("functional", "smoke", "e2e")),
    ToolSpec("upsert_currency_code", "conversion", "Restricted (RTPE-EC in qa2 only): the session's one currency code "
             "<tag>_K for a currency it created, read back. No API deletes a code: it stays as an accepted permanent "
             "leftover (user decision 2026-11-30); one per session, never in a loop.",
             "write-own", (Param("currency", "string", "currency of the code (ledger)"),
                           Param("denominator", "integer", "precision 1/denominator", 1000, minimum=1),
                           Param("rounding", "string", "rounding mode", "UP"), TIMEOUT),
             _upsert_currency_code, requires=("currency",),
             operations=("conversion.upsertCurrencyCode", "conversion.currencyCodeOne"), types=("e2e", "functional"),
             notes="verified-behavior conversion-currency-code-undeletable; catalog/leftovers.yaml permanent rule "
                   "currency-code-per-run; catalog/approvals.yaml currency-codes-rtpe-ec"),
    ToolSpec("delete_currency", "conversion", "Delete a currency this session created: one DELETE (never retried), then read "
             "until 404; records status, latency and error id.",
             "write-own", (Param("code", "string", "currency code (ledger)"), CONS,
                           Param("require_gone", "boolean", "fail when it is still there after timeout_s", True), TIMEOUT),
             _delete_currency, requires=("currency",), operations=("conversion.deleteCurrency", "conversion.currencyOne"),
             component="delete_currency", types=("e2e", "functional")),
    ToolSpec("upsert_currency_pair", "conversion", "Create the conversions of one base currency against n quote currencies "
             "(all created by this session); deprecated uses the deprecated pair endpoint.",
             "write-own", (Param("base", "string", "base currency (ledger)"),
                           Param("quotes", "array", "quote currencies (ledger)", items="string"),
                           Param("rates", "array", "one rate per quote: '1/2', 0.5 or {numerator, denominator}", None, items="any"),
                           Param("effective_on", "string", "effective date", EFFECTIVE_ON),
                           Param("source", "string", "conversion source", "default"),
                           Param("deprecated", "boolean", "POST /currency/conversion/pair (deprecated) instead of the current "
                                 "endpoint", False), CONS, TIMEOUT),
             _upsert_currency_pair, requires=("currency",), produces=("conversion",), cleanup="delete_conversion",
             operations=("conversion.upsertConversion", "conversion.deprecatedUpsertConversion", "conversion.conversionFetch"),
             component="upsert_currency_pair", types=("e2e", "functional")),
    ToolSpec("fetch_conversions", "conversion", "Fetch conversions for BASE/QUOTE pairs (direct), optionally checking rates.",
             "read", (Param("pairs", "array", "pairs 'BASE/QUOTE'", items="string"),
                      Param("on", "string", "effective date", FETCH_ON), Param("source", "string", "source", "default"),
                      Param("deprecated", "boolean", "use the deprecated batch endpoint", False),
                      Param("expected", "object", "expected rate per pair {'B/Q': '1/2'}", None), CONS),
             _fetch_conversions, requires=("conversion",),
             operations=("conversion.conversionFetch", "conversion.deprecatedConversionBatch"),
             component="fetch_conversions", types=("functional", "smoke", "e2e")),
    ToolSpec("delete_conversion", "conversion", "Delete one currency pair this session created (sent once).",
             "write-own", (Param("base", "string", "base currency"), Param("quote", "string", "quote currency"), CONS, TIMEOUT),
             _delete_conversion, requires=("conversion",), operations=("conversion.deleteConversion", "conversion.conversionFetch"),
             component=None, types=("e2e", "functional")),
]
