"""Read-only probe for lookup table listing failures (GET /table returning 500).

1. GET /table under each consistency level and with/without the metadata cache.
   If one variation works, the problem is consistency or cache related (see B2BL3-10529: LOCAL_SERIAL timeouts).
2. GET /table/name/{name} for every lookup name the account's datasets should contain.
   A 500 on a single name points at the broken table metadata; 404s show tables that are missing.

Only GET requests. Nothing is created, changed or deleted.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from .. import catalog
from ..auth import TokenProvider
from ..http import Http
from ..target import Target
from .health_check import describe_failure

CONSISTENCY = (None, "HIGHEST", "NORMAL", "LOWEST")
CACHE = (None, "disable.metadata")
RANGE = re.compile(r"^(?P<prefix>.*?)(?P<a>\d+)\.\.(?P=prefix)(?P<b>\d+)$")


def expand(spec: str) -> list[str]:
    """'LOOKUP1..LOOKUP15' -> ['LOOKUP1', ..., 'LOOKUP15']. Anything else is returned as one name."""
    match = RANGE.match(spec.strip())
    if not match:
        return [spec.strip()]
    prefix, start, end = match["prefix"], int(match["a"]), int(match["b"])
    return [f"{prefix}{i}" for i in range(start, end + 1)]


def expected_lookup_names(target: Target, limit: int = 100) -> list[str]:
    datasets = catalog.load("datasets")["datasets"]
    names: list[str] = []
    for dataset in target.service_account.datasets:
        spec = (datasets.get(dataset) or {}).get("lookup", {}).get("lookups")
        if spec:
            names.extend(expand(spec))
    return names[:limit]


@dataclass(frozen=True)
class ProbeResult:
    label: str
    url: str
    status: int | None
    elapsed_ms: float
    detail: str | None = None


def build_plan(target: Target, limit: int = 100) -> list[tuple[str, str, dict[str, str]]]:
    base = target.service_base_url("lookup")
    plan: list[tuple[str, str, dict[str, str]]] = []
    for consistency in CONSISTENCY:
        for cache in CACHE:
            headers: dict[str, str] = {}
            if consistency:
                headers["pros-hvs-consistency"] = consistency
            if cache:
                headers["pros-rtpe-cache"] = cache
            label = f"list consistency={consistency or 'default'} cache={cache or 'default'}"
            plan.append((label, f"{base}/table", headers))
    for name in expected_lookup_names(target, limit):
        plan.append((f"table {name}", f"{base}/table/name/{quote(name, safe='')}", {}))
    return plan


def run(target: Target, http: Http, tokens: TokenProvider, limit: int = 100) -> list[ProbeResult]:
    results: list[ProbeResult] = []
    for label, url, headers in build_plan(target, limit):
        started = time.perf_counter()
        try:
            token = tokens.token("lookup")
            response = http.request("GET", url, headers={"Authorization": f"Bearer {token}", **headers})
        except httpx.HTTPError as exc:
            results.append(ProbeResult(label, url, None, (time.perf_counter() - started) * 1000, type(exc).__name__))
            continue
        elapsed = (time.perf_counter() - started) * 1000
        detail = describe_failure(response) if response.status_code >= 500 else None
        results.append(ProbeResult(label, url, response.status_code, elapsed, detail))
    return results


UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
LOOKUP_NAME = re.compile(r"\bLOOKUP_?\d+\b|\bLookup-\d+\b|\bLOOK-[A-Z0-9]+-\d+\b")


def expected_method_names(target: Target, limit: int = 40) -> list[str]:
    datasets = catalog.load("datasets")["datasets"]
    names: list[str] = []
    for dataset in target.service_account.datasets:
        spec = (datasets.get(dataset) or {}).get("evaluation", {}).get("pricing_methods")
        if isinstance(spec, str):
            names.extend(expand(spec))
    return names[:limit]


def follow_methods(
    target: Target, http: Http, tokens: TokenProvider, max_ids: int = 200
) -> tuple[list[tuple[str, int | None, list[str]]], list[ProbeResult]]:
    """GET each expected pricing method, collect the lookup names and UUIDs it references, then GET
    /table/id/<uuid> for every UUID. A 500 there means a table id that exists but whose metadata is broken
    (for example half deleted). UUIDs that are not table ids simply answer 404."""
    eval_base = target.service_base_url("evaluation")
    lookup_base = target.service_base_url("lookup")
    methods: list[tuple[str, int | None, list[str]]] = []
    uuids: list[str] = []
    for name in expected_method_names(target):
        try:
            response = http.request(
                "GET", f"{eval_base}/method/name/{quote(name, safe='')}",
                headers={"Authorization": f"Bearer {tokens.token('evaluation')}"},
            )
        except httpx.HTTPError:
            methods.append((name, None, []))
            continue
        text = response.text if response.status_code == 200 else ""
        methods.append((name, response.status_code, sorted(set(LOOKUP_NAME.findall(text)))))
        for found in UUID.findall(text):
            if found.lower() not in uuids:
                uuids.append(found.lower())
    checks: list[ProbeResult] = []
    for table_id in uuids[:max_ids]:
        url = f"{lookup_base}/table/id/{table_id}"
        started = time.perf_counter()
        try:
            response = http.request("GET", url, headers={"Authorization": f"Bearer {tokens.token('lookup')}"})
        except httpx.HTTPError as exc:
            checks.append(ProbeResult(f"id {table_id}", url, None, 0.0, type(exc).__name__))
            continue
        detail = describe_failure(response) if response.status_code >= 500 else None
        name = ""
        if response.status_code == 200:
            try:
                name = str(response.json().get("name", ""))
            except (ValueError, AttributeError):
                name = ""
        checks.append(ProbeResult(f"id {table_id} {name}".strip(), url, response.status_code,
                                  (time.perf_counter() - started) * 1000, detail))
    return methods, checks


def summarize_methods(methods: list[tuple[str, int | None, list[str]]], checks: list[ProbeResult]) -> str:
    lines = [f"Pricing methods ({len(methods)}): which lookups they reference"]
    for name, status, lookups in methods:
        lines.append(f"  HTTP {status}  {name:<8} -> {', '.join(lookups) or '-'}")
    counts: dict[str, int] = {}
    for c in checks:
        counts[str(c.status)] = counts.get(str(c.status), 0) + 1
    lines.append(f"UUIDs referenced by those methods, checked as lookup table ids ({len(checks)}): "
                 + ", ".join(f"HTTP {k}: {v}" for k, v in sorted(counts.items())))
    for c in checks:
        if c.status == 200:
            lines.append(f"  200  {c.label}")
        elif c.status is None or c.status >= 500:
            lines.append(f"  {c.status}  {c.label}  {c.detail or ''}")
    return "\n".join(lines)


def summarize(results: list[ProbeResult]) -> str:
    lines = ["GET /table variations:"]
    for r in results:
        if r.label.startswith("list "):
            lines.append(f"  HTTP {r.status}  {r.elapsed_ms:6.0f} ms  {r.label}")
            if r.detail:
                lines.append(f"        {r.detail}")
    tables = [r for r in results if r.label.startswith("table ")]
    if tables:
        by_status: dict[str, list[str]] = {}
        for r in tables:
            by_status.setdefault(str(r.status), []).append(r.label.removeprefix("table "))
        lines.append(f"GET /table/name/<name> for {len(tables)} expected dataset lookups:")
        for status, names in sorted(by_status.items()):
            shown = ", ".join(names) if len(names) <= 20 else ", ".join(names[:20]) + f", ... (+{len(names) - 20})"
            lines.append(f"  HTTP {status}: {len(names)}  {shown}")
        for r in tables:
            if r.detail:
                lines.append(f"  500 on {r.label}: {r.detail}")
    return "\n".join(lines)
