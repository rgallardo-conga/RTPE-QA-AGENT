"""Batch evaluation of price items against dataset1 (PM1..PM5). Port of tools/k6/api/evaluation.js.

Request:  POST <evaluation>/method/name/PM<n>/values/batch[/v2]?on=<date>[&cur=CUR<k>]
Payload:  {"batchItems": [{"key": [{"dimName": "DIM1", "nodeName": <node>}, ... DIM5]}]}
Expected: the last element of every item result is node * n (PM<n> uses LOOKUP1..LOOKUPn),
          times currency(node)/k when converting to CUR<k> (currency(node) = node % 100, 100 when 0).

Evaluating does not change any data, so it is allowed on the read-only datasets.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from datetime import date

import httpx

from .. import catalog
from ..auth import TokenProvider
from ..http import Http
from ..target import GuardError, Target
from .health_check import describe_failure

NUM_DIMENSIONS = 5
MAX_NODE = 1_000_000
TOLERANCE = 0.1


def max_pricing_method(target: Target) -> int:
    """Highest usable PM<n> for the account's dataset (dataset1: 5)."""
    if "dataset1" not in target.service_account.datasets:
        raise GuardError(
            f"Account {target.service_account.name} does not hold dataset1 (DIM1..5, LOOKUP1..5, PM1..5). "
            "Use control-developers (global-platform-qe holds it too, but only with the user's approval before every "
            "use: --approval <id>)."
        )
    return int(catalog.load("datasets")["datasets"]["dataset1"]["evaluation"].get("max_num_lookups", 5))


def current_currency(node: int) -> int:
    if node < 100:
        return node
    return 100 if node % 100 == 0 else node % 100


def expected_value(node: int, num_lookups: int, target_currency: int | None) -> float:
    value = node * num_lookups
    if target_currency is None:
        return float(value)
    return value * current_currency(node) / target_currency


def pick_nodes(batch_size: int, seed: int) -> list[int]:
    rng = random.Random(seed)
    return [rng.randint(1, MAX_NODE) for _ in range(batch_size)]


def build_payload(nodes: list[int]) -> dict:
    return {
        "batchItems": [
            {"key": [{"dimName": f"DIM{d}", "nodeName": node} for d in range(1, NUM_DIMENSIONS + 1)]}
            for node in nodes
        ]
    }


def build_url(target: Target, pm: int, *, version: str = "v1", currency: int | None = None, on: date | None = None) -> str:
    base = f"{target.service_base_url('evaluation')}/method/name/PM{pm}/values/batch"
    if version == "v2":
        base += "/v2"
    query = f"on={(on or date.today()).isoformat()}"
    if currency is not None:
        query += f"&cur=CUR{currency}"
    return f"{base}?{query}"


@dataclass
class EvalResult:
    pm: int
    url: str
    status: int | None
    elapsed_ms: float
    items: int
    correct: int = 0
    mismatches: list[str] = field(default_factory=list)
    detail: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == 200 and self.items > 0 and self.correct == self.items


def check_response(body: dict, nodes: list[int], pm: int, currency: int | None) -> tuple[int, list[str]]:
    results = body.get("itemResults") if isinstance(body, dict) else None
    if not isinstance(results, list):
        return 0, ["response has no itemResults"]
    if len(results) != len(nodes):
        return 0, [f"itemResults has {len(results)} items, batch had {len(nodes)}"]
    correct, mismatches = 0, []
    for node, item in zip(nodes, results):
        elements = item.get("elements") if isinstance(item, dict) else None
        value = elements[-1].get("value") if isinstance(elements, list) and elements else None
        expected = expected_value(node, pm, currency)
        try:
            if value is not None and abs(float(value) - expected) < TOLERANCE:
                correct += 1
                continue
        except (TypeError, ValueError):
            pass
        if len(mismatches) < 3:
            mismatches.append(f"node {node}: expected {expected:g}, got {value!r}")
    return correct, mismatches


def evaluate(
    target: Target,
    http: Http,
    tokens: TokenProvider,
    pm: int,
    nodes: list[int],
    *,
    version: str = "v1",
    currency: int | None = None,
    on: date | None = None,
) -> EvalResult:
    limit = max_pricing_method(target)
    if not 1 <= pm <= limit:
        raise GuardError(f"PM{pm} is not usable: dataset1 is used only up to PM{limit} (LOOKUP1..LOOKUP{limit}).")
    if currency is not None and not 1 <= currency <= 100:
        raise GuardError("Target currency must be CUR1..CUR100.")
    url = build_url(target, pm, version=version, currency=currency, on=on)
    started = time.perf_counter()
    try:
        response = http.request(
            "POST", url, headers={"Authorization": f"Bearer {tokens.token('evaluation')}"}, json=build_payload(nodes)
        )
    except httpx.HTTPError as exc:
        return EvalResult(pm, url, None, (time.perf_counter() - started) * 1000, len(nodes), detail=type(exc).__name__)
    elapsed = (time.perf_counter() - started) * 1000
    if response.status_code != 200:
        return EvalResult(pm, url, response.status_code, elapsed, len(nodes), detail=describe_failure(response))
    try:
        body = response.json()
    except ValueError:
        return EvalResult(pm, url, 200, elapsed, len(nodes), detail="response is not JSON")
    correct, mismatches = check_response(body, nodes, pm, currency)
    return EvalResult(pm, url, 200, elapsed, len(nodes), correct, mismatches)


def smoke(
    target: Target,
    http: Http,
    tokens: TokenProvider,
    *,
    pms: list[int],
    batch_size: int = 10,
    seed: int = 1,
    version: str = "v1",
    currency: int | None = None,
) -> list[EvalResult]:
    """One batch per pricing method. Same seed -> same nodes, so runs are comparable."""
    return [
        evaluate(target, http, tokens, pm, pick_nodes(batch_size, seed + pm), version=version, currency=currency)
        for pm in pms
    ]


def summarize(results: list[EvalResult]) -> str:
    lines = []
    for r in results:
        mark = "PASS" if r.ok else "FAIL"
        status = f"HTTP {r.status}" if r.status is not None else f"error {r.detail}"
        lines.append(f"  {mark:<5} {r.elapsed_ms:7.0f} ms  {status:<10} PM{r.pm}  {r.correct}/{r.items} items correct")
        if not r.ok:
            lines.append(f"        POST {r.url}")
            for mismatch in r.mismatches:
                lines.append(f"        {mismatch}")
            if r.detail and r.status is not None:
                lines.append(f"        {r.detail}")
    passed = sum(1 for r in results if r.ok)
    lines.append(f"{passed}/{len(results)} pricing methods passed")
    return "\n".join(lines)
