"""Read-only health check: the same 22 GETs as RTPEPerformanceTestSuite/k6/scenarios/read-only/
service-health-check.js. Needs no fixture and creates or deletes nothing, so it is safe anywhere.

Liveness is checked through each service's real list endpoint, not /version (see
catalog/verified-behavior.yaml). uom only serves /pop/uom/*; the conversion routes live on conversion.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

import httpx

from .. import catalog
from ..auth import TokenProvider
from ..http import Http
from ..redact import redact_object
from ..target import Target

ENDPOINT_SPECS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("dimension", (("/dimensions", "list of accessible dimensions"),)),
    ("lookup", (("/table", "list of lookup tables (id/name only)"),)),
    (
        "evaluation",
        (
            ("/ping", "liveness ping"),
            ("/method", "list of pricing methods"),
            ("/formula", "supported data types and operator categories"),
            ("/formula/function", "supported formula functions"),
            ("/formula/operator", "supported formula operators"),
            ("/formula/type", "supported formula data types"),
        ),
    ),
    (
        "conversion",
        (
            ("/currency", "list of accessible currencies"),
            ("/currency/code", "list of currency code objects"),
            ("/unit", "list of units of measure"),
            ("/unit/category", "list of unit-of-measure categories"),
            ("/unit/version", "list of unit-of-measure versions"),
        ),
    ),
    (
        "uom",
        (
            ("/pop/uom/standard/unit", "list of standard UoMs"),
            ("/pop/uom/standard/category", "list of standard UoM categories"),
            ("/pop/uom/category", "list of saved UoM categories"),
            ("/pop/uom/unit", "list of saved UoMs"),
        ),
    ),
    (
        "prontoui",
        (
            ("/menus", "top-level navigation menus"),
            ("/resources", "localized resource strings"),
            ("/gateway/dimensions", "dimension list via BFF gateway"),
            ("/gateway/method", "pricing method list via BFF gateway"),
            ("/gateway/lookup", "lookup list via BFF gateway"),
        ),
    ),
)


@dataclass(frozen=True)
class PlannedRequest:
    service: str
    description: str
    url: str
    method: str = "GET"
    accepted: tuple[int, ...] = (200,)


@dataclass(frozen=True)
class Result:
    request: PlannedRequest
    status: int | None
    elapsed_ms: float
    ok: bool
    error: str | None = None
    detail: str | None = None  # on failure: who answered (headers) and a short, redacted body excerpt
    known_issue: str | None = None  # id in catalog/verified-behavior.yaml when this check is a known failure
    gap: str | None = None  # the account may not call this service here (account gap): not sent, not a failure


def known_issue_for(target: Target, item: "PlannedRequest") -> str | None:
    """The verified-behavior id that lists this check as a known failure for the target's tenant."""
    tenant = target.service_account.tenant_id
    for entry in catalog.load("verified-behavior") or []:
        for known in entry.get("known_failures") or []:
            if (
                known.get("tenant") == tenant
                and known.get("service") == item.service
                and item.url.endswith(known.get("path", "\0"))
            ):
                return entry["id"]
    return None


SOURCE_HEADERS = ("server", "via", "x-request-id", "x-correlation-id", "x-envoy-upstream-service-time", "content-type")


def describe_failure(response: httpx.Response, max_body: int = 200) -> str:
    """Short diagnostic for a failed call: which component answered and what it said.

    Response bodies of the RTPE data services carry no credentials, but JSON is still redacted key by key.
    """
    parts = [f"{h}={response.headers[h][:60]}" for h in SOURCE_HEADERS if h in response.headers]
    try:
        body = json.dumps(redact_object(response.json()), separators=(",", ":"))
    except ValueError:
        body = " ".join(response.text.split())
    if len(body) > max_body:
        body = body[:max_body] + "..."
    parts.append(f"body={body or '<empty>'}")
    return " | ".join(parts)


def build_plan(target: Target) -> list[PlannedRequest]:
    plan: list[PlannedRequest] = []
    for service, endpoints in ENDPOINT_SPECS:
        base = target.service_base_url(service)
        for path, description in endpoints:
            plan.append(PlannedRequest(service, f"{service}: {description}", f"{base}{path}"))
    return plan


def format_plan(plan: list[PlannedRequest]) -> str:
    return "\n".join(f"  {p.method} {p.url}   ({p.description})" for p in plan)


def run(target: Target, http: Http, tokens: TokenProvider) -> list[Result]:
    results: list[Result] = []
    for item in build_plan(target):
        gap = target.service_account.denied_reason(item.service)
        if gap:
            results.append(Result(item, None, 0.0, False, "account gap", detail=gap, gap=gap))
            continue
        started = time.perf_counter()
        try:
            token = tokens.token(item.service)
            response = http.request(item.method, item.url, headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            elapsed = (time.perf_counter() - started) * 1000
            results.append(Result(item, None, elapsed, False, type(exc).__name__, known_issue=known_issue_for(target, item)))
            continue
        elapsed = (time.perf_counter() - started) * 1000
        ok = response.status_code in item.accepted
        results.append(
            Result(
                item,
                response.status_code,
                elapsed,
                ok,
                detail=None if ok else describe_failure(response),
                known_issue=known_issue_for(target, item),
            )
        )
    return results


def all_failures_known(results: list[Result]) -> bool:
    return all(r.ok or r.known_issue or r.gap for r in results)


def summarize(results: list[Result]) -> str:
    passed = sum(1 for r in results if r.ok)
    gaps = sum(1 for r in results if r.gap)
    known = sorted({r.known_issue for r in results if not r.ok and r.known_issue and not r.gap})
    fixed = sorted({r.known_issue for r in results if r.ok and r.known_issue})
    lines = []
    for r in results:
        mark = "PASS" if r.ok else ("GAP" if r.gap else ("KNOWN" if r.known_issue else "FAIL"))
        detail = f"HTTP {r.status}" if r.status is not None else f"error {r.error}"
        lines.append(f"  {mark}  {r.elapsed_ms:7.0f} ms  {detail:<12} {r.request.description}")
        if r.gap:
            lines.append(f"        not sent: account gap ({r.gap})")
        elif not r.ok:
            lines.append(f"        GET {r.request.url}")
            if r.known_issue:
                lines.append(f"        known issue: {r.known_issue} (catalog/verified-behavior.yaml)")
            if r.detail:
                lines.append(f"        {r.detail}")
    unknown = sum(1 for r in results if not r.ok and not r.known_issue and not r.gap)
    summary = f"{passed}/{len(results)} checks passed"
    if known:
        summary += f", {len(results) - passed - unknown - gaps} known issues ({', '.join(known)}), {unknown} new failures"
    if gaps:
        summary += f", {gaps} not sent (account gap, catalog/service-accounts.yaml)"
    lines.append(summary)
    for issue in fixed:
        lines.append(f"Known issue {issue} now PASSES: consider closing it in catalog/verified-behavior.yaml")
    return "\n".join(lines)
