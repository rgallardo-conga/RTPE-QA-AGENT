"""Read sweep: send every GET of the specs that can be parameterized from the datasets, check the status and
the response against the spec (contract), and classify each result.

Read-only by construction: only GET operations are planned, so it is allowed in every resolved target
(also preview/prod with their smoke account, where only parameter-free GETs resolve).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from . import catalog, openapi, policy, schema
from .generic import GenericClient
from .target import GuardError, Target

_INDEX = re.compile(r"^(?P<key>[^\[]*)\[(?P<sel>[^\]]+)\]$")


class Unresolved(Exception):
    """A parameter value is not available for this account."""


def extract(data: Any, expr: str) -> Any:
    if expr == "$":  # the whole body is the value (e.g. a bare version id)
        if isinstance(data, (dict, list)) or data is None:
            raise Unresolved("the body is not a scalar")
        return data
    cur = data
    for part in expr.split("."):
        if part == "first":
            cur = _first_list(cur)
            if not cur:
                raise Unresolved("empty list")
            cur = cur[0]
            continue
        m = _INDEX.match(part)
        key, sel = (m.group("key"), m.group("sel")) if m else (part, None)
        if key:
            if not isinstance(cur, dict) or key not in cur:
                raise Unresolved(f"no {key!r}")
            cur = cur[key]
        if sel is not None:
            if not isinstance(cur, list):
                raise Unresolved(f"{key or 'value'} is not a list")
            if sel.lstrip("-").isdigit():
                index = int(sel)
                if not -len(cur) <= index < len(cur):
                    raise Unresolved("index out of range")
                cur = cur[index]
            else:
                k, _, v = sel.partition("=")
                match = [x for x in cur if isinstance(x, dict) and str(x.get(k)) == v]
                if not match:
                    raise Unresolved(f"no item with {k}={v}")
                cur = match[0]
    if isinstance(cur, (dict, list)) or cur is None:
        raise Unresolved("value is not a scalar")
    return cur


def _first_list(data: Any) -> list | None:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                return value
        for value in data.values():
            found = _first_list(value)
            if found is not None:
                return found
    return None


@dataclass
class Resolver:
    """Parameter values for a target: static dataset values plus values discovered with GETs (cached)."""

    target: Target
    fetch: Callable[[str, str, dict[str, str]], Any] | None = None  # (service, op, path) -> JSON; None in dry run
    cache: dict[str, Any] = field(default_factory=dict)
    # values of a run-owned fixture (rtpe-qa sweep --fixture): they win over every other source; by_service overrides
    extra: dict[str, Any] = field(default_factory=dict)
    extra_by_service: dict[str, dict[str, Any]] = field(default_factory=dict)

    def _rules(self) -> tuple[dict[str, Any], dict[str, Any]]:
        cfg = catalog.load("sweep")
        static: dict[str, Any] = {}
        discover: dict[str, Any] = dict(cfg.get("common", {}).get("discover", {}))
        account = self.target.service_account
        names = [*account.datasets, *(n for n, ds in (cfg.get("datasets") or {}).items()
                                      if account.name in ((ds or {}).get("accounts") or []) and n not in account.datasets)]
        for name in names:
            ds = cfg.get("datasets", {}).get(name) or {}
            static.update(ds.get("static") or {})
            discover.update(ds.get("discover") or {})
        return static, discover

    def value(self, param: str, op: openapi.Operation) -> str:
        own = {**self.extra, **(self.extra_by_service.get(op.service) or {})}
        if param in own:
            return str(own[param])
        static, discover = self._rules()
        for key, rule in discover.items():  # rules aimed at a specific param of specific ops win
            if rule.get("for_param") == param and op.operation_id in (rule.get("for_ops") or []):
                return self._discover(key, rule)
        if param in static:
            return str(static[param])
        if param in discover and not discover[param].get("for_param"):
            return self._discover(param, discover[param])
        raise Unresolved(f"no value for {param!r} for {self.target.service_account.name}")

    def _discover(self, key: str, rule: dict[str, Any]) -> str:
        if key in self.cache:
            value = self.cache[key]
            if isinstance(value, Unresolved):
                raise value
            return value
        if self.fetch is None:
            return f"<{key} from {rule['service']}.{rule['op']}>"
        try:
            data = self.fetch(rule["service"], rule["op"], {k: str(v) for k, v in (rule.get("path") or {}).items()})
            exprs = rule["extract"] if isinstance(rule["extract"], list) else [rule["extract"]]
            value = None
            for i, expr in enumerate(exprs):  # alternatives in order: the first that resolves
                try:
                    value = str(extract(data, expr))
                    break
                except Unresolved:
                    if i == len(exprs) - 1:
                        raise
        except Unresolved as exc:
            self.cache[key] = Unresolved(f"{key}: {exc}")
            raise self.cache[key]
        self.cache[key] = value
        return value


def fetcher(client: Any) -> Callable[[str, str, dict[str, str]], Any]:
    """A live discovery read through the client's guards: one GET, its parsed body (any other status: Unresolved)."""
    def fetch(service: str, op_id: str, path: dict[str, str]) -> Any:
        res = client.call(client.plan(service, op_id, path=path), max_chars=200)
        if res.status != 200:
            raise Unresolved(f"{service}.{op_id} -> HTTP {res.status}")
        return res.data
    return fetch

@dataclass
class SweepResult:
    op: openapi.Operation
    url: str | None
    status: int | None
    elapsed_ms: float
    verdict: str  # pass | contract | drift | client | server | known | skipped | error
    detail: str = ""


def _skips() -> dict[tuple[str, str], str]:
    return {(s["service"], s["op"]): s["reason"] for s in catalog.load("sweep").get("skip", [])}


def known_issue(target: Target, service: str, path: str) -> str | None:
    for entry in catalog.load("verified-behavior"):
        for kf in entry.get("known_failures") or []:
            if kf.get("service") == service and kf.get("path") == path and kf.get("tenant") in (None, target.service_account.tenant_id):
                return entry["id"]
    return None


def documented_drift(op: openapi.Operation, errors: list[str]) -> str | None:
    """Ids of the verified-behavior entries whose `contract` rules explain every schema difference, or None."""
    ids: list[str] = []
    for error in errors:
        hit = _contract_rule(op, error)
        if hit is None:
            return None
        if hit not in ids:
            ids.append(hit)
    return ", ".join(ids) if ids else None


def undocumented(op: openapi.Operation, errors: list[str]) -> list[str]:
    """The schema differences no `contract` rule of catalog/verified-behavior.yaml explains."""
    return [e for e in errors if _contract_rule(op, e) is None]


def _contract_rule(op: openapi.Operation, error: str) -> str | None:
    import re

    for entry in catalog.load("verified-behavior"):
        for rule in entry.get("contract") or []:
            if rule["service"] == op.service and op.operation_id in rule.get("ops", [op.operation_id]) \
                    and re.search(rule["error"], error):
                return entry["id"]
    return None


def expected_answer(op: openapi.Operation, status: int, body: str) -> str | None:
    """Reason when catalog/sweep.yaml `expect` documents this non-2xx answer for the dataset tenant (the route works;
    the object or the configuration is absent by data), else None."""
    for e in catalog.load("sweep").get("expect", []):
        if e["service"] == op.service and e["op"] == op.operation_id and e["status"] == status and e["error"] in body:
            return f"{e['error']}: {e['reason']}"
    return None


def smoke_reads() -> frozenset[str]:
    """Operation keys of the smoke subset (`smoke_reads` in catalog/sweep.yaml)."""
    return frozenset(catalog.load("sweep").get("smoke_reads") or ())


def smoke_extra_keys() -> frozenset[str]:
    """Read-only POSTs and negative reads of the smoke subset (`smoke_extra` in catalog/sweep.yaml). They are planned
    like the read load plans them (bodies and negative values of catalog/load-reads.yaml, readload.dataset_endpoints):
    the guards accept only reads, and the answers the load accepts for the endpoint count as a pass."""
    return frozenset(catalog.load("sweep").get("smoke_extra") or ())


def plan_extra(client: GenericClient, resolver: Resolver, services: list[str] | None = None,
               operation: str | None = None) -> list[tuple[openapi.Operation, Any, str, Any]]:
    """[(op, PlannedCall | None, reason, Endpoint | None)] for the `smoke_extra` operations."""
    from . import readload

    keys = smoke_extra_keys()
    ops = {o.key: o for o in openapi.load_operations() if o.key in keys
           and (not services or o.service in services) and (not operation or o.operation_id == operation)}
    account = client.target.service_account
    out: list[tuple[openapi.Operation, Any, str, Any]] = []
    for service in sorted({o.service for o in ops.values()}):
        mine = {k: o for k, o in ops.items() if o.service == service}
        dataset = readload.dataset_for_account(account, service)
        if dataset is None or readload.values_free(dataset):
            out += [(o, None, f"skip: {account.name} holds no dataset with values for {service}", None) for o in mine.values()]
            continue
        try:
            endpoints, excluded = readload.dataset_endpoints(client, service, dataset, resolver)
        except GuardError as exc:
            out += [(o, None, f"skip: {exc}", None) for o in mine.values()]
            continue
        found = {e.key: e for e in endpoints}
        why = dict(excluded)
        for key, op in mine.items():
            if key in found:
                out.append((op, found[key].variants[0], "", found[key]))
            else:
                out.append((op, None, f"unresolved: {why.get(key, 'not an eligible read')}", None))
    return out


def plan(client: GenericClient, resolver: Resolver, services: list[str] | None = None,
         operation: str | None = None, smoke: bool = False) -> list[tuple[openapi.Operation, Any, str]]:
    """[(op, PlannedCall | None, reason)] for every GET of the selected services (or one operationId); with `smoke`,
    also the `smoke_extra` read-only POSTs and negative reads."""
    extra = [(op, planned, reason) for op, planned, reason, _ in plan_extra(client, resolver, services, operation)] if smoke else []
    return plan_gets(client, resolver, services, operation, smoke) + extra


def plan_gets(client: GenericClient, resolver: Resolver, services: list[str] | None = None,
              operation: str | None = None, smoke: bool = False) -> list[tuple[openapi.Operation, Any, str]]:
    """The GET part of `plan`."""
    out = []
    skips = _skips()
    only = smoke_reads() if smoke else None
    for op in openapi.load_operations():
        if op.method != "GET" or (services and op.service not in services) or (operation and op.operation_id != operation):
            continue
        if only is not None and op.key not in only:
            continue
        if (op.service, op.operation_id) in skips:
            out.append((op, None, f"skip: {skips[(op.service, op.operation_id)]}"))
            continue
        served = policy.not_served(op)
        if served:
            out.append((op, None, f"skip: not served (catalog/verified-behavior.yaml {served})"))
            continue
        gap = client.target.service_account.denied_reason(op.service)
        if gap:
            out.append((op, None, f"skip: account gap ({gap})"))
            continue
        try:
            path = {p: resolver.value(p, op) for p in op.path_params}
            query = {p.name: resolver.value(p.name, op) for p in op.params if p.where == "query" and p.required}
            out.append((op, client.plan(op.service, op.operation_id, path=path, query=query), ""))
        except (Unresolved, GuardError) as exc:
            out.append((op, None, f"unresolved: {exc}"))
    return out


def run(client: GenericClient, resolver: Resolver, services: list[str] | None = None, pause_s: float = 0.0,
        operation: str | None = None, smoke: bool = False) -> list[SweepResult]:
    results: list[SweepResult] = []
    if smoke:
        for op, planned, reason, endpoint in plan_extra(client, resolver, services, operation):
            if planned is None:
                results.append(SweepResult(op, None, None, 0.0, "skipped", reason))
                continue
            try:
                res = client.call(planned, max_chars=300)
            except httpx.HTTPError as exc:
                results.append(SweepResult(op, planned.url, None, 0.0, "error", type(exc).__name__))
                continue
            if endpoint.accepts(res.status):
                note = "" if 200 <= res.status < 300 else f"documented answer HTTP {res.status} ({endpoint.why}; {endpoint.source})"
                verdict, detail = "pass", note
                if 200 <= res.status < 300:
                    verdict, detail = classify(op, res.status, res.data, res.body)
            else:
                verdict, detail = classify(op, res.status, res.data, res.body)
            results.append(SweepResult(op, planned.url, res.status, res.elapsed_ms, verdict, detail))
            if pause_s:
                time.sleep(pause_s)
    for op, planned, reason in plan_gets(client, resolver, services, operation, smoke):
        if planned is None:
            results.append(SweepResult(op, None, None, 0.0, "skipped", reason))
            continue
        try:
            res = client.call(planned, max_chars=300)
        except httpx.HTTPError as exc:
            results.append(SweepResult(op, planned.url, None, 0.0, "error", type(exc).__name__))
            continue
        concrete = planned.url.split("/api", 1)[1] if "/api" in planned.url else planned.url
        verdict, detail = classify(op, res.status, res.data, res.body)
        if verdict not in ("pass", "contract"):
            expected = expected_answer(op, res.status, res.body)
            issue = known_issue(client.target, op.service, concrete)
            if expected:
                verdict, detail = "pass", f"expected for the dataset tenant ({expected}, catalog/sweep.yaml)"
            elif issue:
                verdict, detail = "known", f"{issue}: {detail}"
        results.append(SweepResult(op, planned.url, res.status, res.elapsed_ms, verdict, detail))
        if pause_s:
            time.sleep(pause_s)
    return results


def classify(op: openapi.Operation, status: int, data: Any, body: str) -> tuple[str, str]:
    if 200 <= status < 300:
        errors = schema.check_response(op, status, data)
        if not errors:
            return "pass", ""
        documented = documented_drift(op, errors)
        if documented:
            return "pass", f"documented spec drift (catalog/verified-behavior.yaml {documented})"
        return "contract", "; ".join(errors[:3])
    if status in (404, 405, 501) and str(status) not in openapi.response_schemas(op):
        return "drift", f"HTTP {status}: route documented but not served (or object absent) | {body[:150]}"
    if status >= 500:
        return "server", body[:200]
    return "client", body[:200]


def summarize(results: list[SweepResult]) -> str:
    from collections import Counter

    lines = []
    order = ["server", "drift", "contract", "client", "error", "known", "pass", "skipped"]
    for verdict in order:
        rows = [r for r in results if r.verdict == verdict]
        if not rows or verdict in ("pass", "skipped"):
            continue
        lines.append(f"\n{verdict.upper()} ({len(rows)})")
        for r in rows:
            lines.append(f"  {r.status or '-':>4} {r.op.service:<10} {r.op.operation_id:<34} {r.url or ''}")
            if r.detail:
                lines.append(f"       {r.detail[:220]}")
    counts = Counter(r.verdict for r in results)
    sent = sum(1 for r in results if r.verdict != "skipped")
    noted = [r for r in results if r.verdict == "pass" and r.detail]
    lines.append(
        f"\n{sent} reads sent, {len(results) - sent} skipped (no value for a parameter). "
        + ", ".join(f"{k} {counts[k]}" for k in order if counts[k])
        + (f" ({len(noted)} of the passes with documented spec drift or an expected answer for the dataset tenant)" if noted else "")
    )
    lines.append("pass = 2xx and matches the spec (or differs only as catalog/verified-behavior.yaml documents); contract = 2xx "
                 "but the body differs from the spec; drift = documented route not served;"
                 " known = open issue in catalog/verified-behavior.yaml")
    return "\n".join(lines)
