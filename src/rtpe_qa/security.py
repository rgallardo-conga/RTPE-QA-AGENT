"""Security checks of the RTPE services (OWASP API Top 10 style, safe realms only).

Service level (`rtpe-qa security`, read-only, one representative GET per service):
S1 no token / S2 malformed token / S3 unsigned (alg=none) JWT / S4 token of another service  -> 401/403
S5 cross-tenant isolation: another tenant's token must not see the dataset tenant's objects   -> 403/404
S6 response headers (X-Powered-By, server version, HSTS)                                      -> warnings
S7 error hygiene: error bodies without stack traces
S8 hostile path values in GETs: never 5xx, never reflected raw
S9 plain HTTP: must redirect or refuse, never serve data
S10 CORS: a foreign Origin must not be echoed together with credentials
S11 TRACE: must not be served (405/403/501)

Per operation (`rtpe-qa security --operations`): S1-S4 against every operation not excluded by rule, writes and
deletes included. Those requests never carry a valid token, and every name, id and body string in them carries the
run tag, so a broken auth check can at most create or touch an object of this run.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from . import catalog, openapi
from .auth import TokenProvider
from .generic import GenericClient
from .http import Http
from .target import GuardError, Target, resolve_target


@dataclass
class Finding:
    check: str
    service: str
    verdict: str  # pass | fail | warn | skip
    detail: str


def _unsigned_jwt(target: Target) -> str:
    def b64(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    claims = {"iss": f"urn:pros:portal:acct:{target.service_account.id}", "sub": "rtpe-qa-agent", "exp": 4102444800}
    return f"{b64({'alg': 'none', 'typ': 'JWT'})}.{b64(claims)}."


def build_plan(target: Target) -> list[str]:
    cfg = catalog.load("security")
    lines = []
    for service, probe in cfg["probes"].items():
        lines.append(f"{service}: S1-S4 auth, S6 headers, S7 error body, S8 {len(cfg['hostile_inputs'])} hostile inputs, S9 http, S10 CORS, S11 TRACE via {probe['op']}")
    lines.append(f"cross-tenant: the main tenant's objects (its dataset's, else the first of its own lists) read with the "
                 f"first of {', '.join(cfg['cross_tenant']['other_accounts'])} of another tenant that needs no approval "
                 f"(expect 403/404)")
    return lines


def run(target: Target, http: Http, tokens: TokenProvider, *, env: dict[str, str] | None = None,
        other_tokens: Callable[[], tuple[Target, TokenProvider]] | None = None) -> list[Finding]:
    if target.tier != "safe":
        raise GuardError("Security checks run only in safe realms (qa1, qa2).")
    cfg = catalog.load("security")
    client = GenericClient(target, http, tokens)
    findings: list[Finding] = []
    auth_fail = tuple(cfg["expected_auth_failure"])
    markers = [re.compile(m) for m in cfg["stack_trace_markers"]]
    services = list(cfg["probes"])

    def add(check: str, service: str, verdict: str, detail: str) -> None:
        findings.append(Finding(check, service, verdict, detail))

    for service, probe in cfg["probes"].items():
        planned = client.plan(service, probe["op"], path=probe.get("path") or {})
        # S1-S3
        for check, auth in (("S1 no token", None), ("S2 malformed token", "not-a-jwt"), ("S3 unsigned JWT", _unsigned_jwt(target))):
            res = _safe_call(client, planned, auth)
            if res is None:
                add(check, service, "warn", "transport error")
            else:
                add(check, service, "pass" if res.status in auth_fail else "fail", f"HTTP {res.status}")
        # S4 token issued for another service
        other = next(s for s in services if s != service and target.host_service(s) != target.host_service(service))
        res = _safe_call(client, planned, tokens.token(other))
        if res is not None:
            add("S4 token of another service", service, "pass" if res.status in auth_fail else "fail", f"{other} token -> HTTP {res.status}")
        # S6 headers on the authenticated response
        res = _safe_call(client, planned, "default")
        if res is not None:
            low = {k.lower(): v for k, v in res.headers.items()}
            for h in cfg["headers"]["must_not"]:
                if h.lower() in low:
                    add("S6 headers", service, "warn", f"{h}: {low[h.lower()][:40]}")
            server = low.get("server", "")
            if server and re.search(cfg["headers"]["server_version_leak"], server):
                add("S6 headers", service, "warn", f"Server header shows a version: {server[:40]}")
            for h in cfg["headers"]["should"]:
                if h.lower() not in low:
                    add("S6 headers", service, "warn", f"missing {h}")
            if not any(f.check == "S6 headers" and f.service == service for f in findings):
                add("S6 headers", service, "pass", "ok")
        # S7 + S8 on the name parameter
        param = probe.get("missing_param")
        if param:
            inputs = ["QA_SECURITY_MISSING_OBJECT"] + [("X" * 4000) if v == "X_LONG" else v for v in cfg["hostile_inputs"]]
            worst = "pass"
            notes = []
            for value in inputs:
                try:
                    p = client.plan(service, probe["op"], path={**(probe.get("path") or {}), param: value})
                except GuardError as exc:
                    notes.append(f"refused locally: {exc}")
                    continue
                res = _safe_call(client, p, "default")
                if res is None:
                    continue
                shown = value if len(value) < 40 else value[:20] + "..."
                if res.status >= 500:
                    worst = "fail"
                    notes.append(f"{shown!r} -> HTTP {res.status}")
                if any(m.search(res.body) for m in markers):
                    worst = "fail"
                    notes.append(f"{shown!r} -> stack trace in the error body")
                if "<script>" in value and "<script>" in res.body:
                    worst = "fail" if worst == "fail" else "warn"
                    notes.append("input reflected raw in the body (check the Content-Type)")
            add("S7/S8 errors and hostile inputs", service, worst, "; ".join(notes[:4]) or f"{len(inputs)} inputs, no 5xx, no stack trace")
        # S9 plain http
        http_url = planned.url.replace("https://", "http://", 1)
        try:
            r = http.request("GET", http_url)
            verdict = "fail" if r.status_code == 200 else "pass"
            add("S9 plain HTTP", service, verdict, f"HTTP {r.status_code}")
        except httpx.HTTPError as exc:
            add("S9 plain HTTP", service, "pass", f"refused ({type(exc).__name__})")
        # S10 CORS
        try:
            r = http.request("GET", planned.url, headers={"Origin": cfg["cors_probe_origin"], "Authorization": f"Bearer {tokens.token(service)}"})
            acao = r.headers.get("access-control-allow-origin", "")
            acac = r.headers.get("access-control-allow-credentials", "").lower() == "true"
            if acao == cfg["cors_probe_origin"] and acac:
                add("S10 CORS", service, "fail", "foreign Origin echoed with credentials=true")
            elif acao == "*" and acac:
                add("S10 CORS", service, "fail", "wildcard origin with credentials=true")
            elif acao == cfg["cors_probe_origin"]:
                add("S10 CORS", service, "warn", "foreign Origin echoed (no credentials)")
            else:
                add("S10 CORS", service, "pass", f"allow-origin={acao or '-'}")
        except httpx.HTTPError as exc:
            add("S10 CORS", service, "warn", type(exc).__name__)
        # S11 TRACE
        try:
            r = http.request("TRACE", planned.url)
            add("S11 TRACE", service, "pass" if r.status_code in (400, 401, 403, 404, 405, 501) else "fail", f"HTTP {r.status_code}")
        except httpx.HTTPError as exc:
            add("S11 TRACE", service, "pass", f"refused ({type(exc).__name__})")

    # S5 cross tenant: objects of the main account's tenant read with another tenant's account (expect 403/404)
    if other_tokens is not None:
        objects = cross_tenant_objects(client, cfg["cross_tenant"])
        other_target, other_provider = other_tokens()
        other_client = GenericClient(other_target, http, other_provider)
        for obj in objects:
            p = other_client.plan(obj["service"], obj["op"], path=obj["path"])
            res = _safe_call(other_client, p, "default")
            if res is None:
                add("S5 cross-tenant", obj["service"], "warn", "transport error")
            else:
                add("S5 cross-tenant", obj["service"], "fail" if res.status == 200 else "pass",
                    f"{other_target.service_account.name} reads {target.service_account.name}'s "
                    f"{list(obj['path'].values())[0]} -> HTTP {res.status}")
        if not objects:
            add("S5 cross-tenant", "-", "skip", f"no object of {target.service_account.name}'s tenant to read")
    else:
        add("S5 cross-tenant", "-", "skip", "no second account that needs no approval (rtpe_qa.tools.tenancy)")
    return findings


def cross_tenant_objects(client: GenericClient, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """The main account's objects: its dataset's (catalog/security.yaml objects), or for an account without a dataset the
    first item of each of its tenant's own lists (read-only; a known failure of the tenant is not read)."""
    from .sweep import _first_list, known_issue

    if client.target.service_account.datasets:
        return list(cfg.get("objects") or [])
    out = []
    for spec in cfg.get("own_lists") or []:
        op = openapi.find(spec["service"], spec["list"])
        if known_issue(client.target, spec["service"], op.path):
            continue
        try:
            res = client.call(client.plan(spec["service"], spec["list"], query={k: str(v) for k, v in (spec.get("query") or {}).items()}),
                              max_chars=0)
        except httpx.HTTPError:
            continue
        items = [i for i in (_first_list(res.data) or []) if isinstance(i, dict) and i.get(spec["field"])] if res.status == 200 else []
        if items:
            out.append({"service": spec["service"], "op": spec["op"], "path": {spec["param"]: str(items[0][spec["field"]])}})
    return out


def _safe_call(client: GenericClient, planned, auth):
    try:
        return client.call(planned, max_chars=4000, auth=auth)
    except httpx.HTTPError:
        return None


# ============================================================================ per-operation auth probes
# S1-S4 for every operation the agent may send (rtpe_qa.policy: excluded operations are never probed). Path values,
# query values and every string of the body carry the run tag, so a broken auth check on a write or delete can at most
# create or touch an object of this run. Probes are planned with probe=True: GenericClient.call refuses to send them
# with the operation's own valid token.

AUTH_PROBES = ("S1 no token", "S2 malformed token", "S3 unsigned JWT", "S4 token of another service")


def _probe_value(op, param, tag: str) -> str:
    """Well-formed value for one path/query parameter (catalog/security.yaml operation_probes.values): names carry the
    run tag, ids are the run's probe UUID (never an existing object)."""
    from .protected import probe_uuid

    values = (catalog.load("security").get("operation_probes") or {}).get("values") or {}
    template = values.get(f"{op.service}.{param.name}", values.get(param.name))
    if template is None:
        template = "{id}" if param.format == "uuid" else "{name}"
    return str(template).format(name=f"{tag}_SEC", id=probe_uuid(tag))


def _tagged(value: Any, tag: str) -> Any:
    """Every scalar that is not a number or a boolean becomes the run-tagged name (strings, and dates that YAML parsed
    out of the spec examples), so the body is JSON and names only the run's own objects."""
    if isinstance(value, list):
        return [_tagged(v, tag) for v in value]
    if isinstance(value, dict):
        return {k: _tagged(v, tag) for k, v in value.items()}
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return f"{tag}_SEC"


def probe_request(op, tag: str) -> dict[str, Any]:
    """path / query / body of the auth probes of one operation (no network): names carry the run tag, ids are the
    run's probe UUID."""
    from . import openapi
    from .generic import _skeleton

    declared = {(p.where, p.name): p for p in op.params}
    path = {n: _probe_value(op, declared.get(("path", n)) or openapi.Param(n, "path", True, "string"), tag)
            for n in op.path_params}
    query = {p.name: _probe_value(op, p, tag) for p in op.params if p.where == "query" and p.required}
    out: dict[str, Any] = {"path": path, "query": query}
    if op.has_body:
        media = openapi.request_media(op)
        if media == "text/plain":
            out["body"] = f"{tag}_SEC"
        elif media == "application/x-www-form-urlencoded":
            out["body"] = {"name": f"{tag}_SEC"}
        else:
            skeleton = _skeleton(op)
            out["body"] = _tagged(skeleton, tag) if skeleton is not None else {}
    return out


def probe_operations(services: list[str] | None = None, operation: str | None = None):
    """Operations that get per-operation auth probes: every operation not excluded by rule (rtpe_qa.policy)."""
    from . import openapi, policy

    out = []
    for op in openapi.load_operations():
        if services and op.service not in services:
            continue
        if operation and op.operation_id != operation:
            continue
        if policy.exclusion(op):
            continue
        out.append(op)
    return out


def plan_operation_probes(client: GenericClient, services: list[str] | None = None, operation: str | None = None):
    """[(op, planned or None, reason)] with the guards applied (dry run: nothing is sent)."""
    if client.guard is None:
        raise GuardError("Per-operation security probes need a run tag (their writes may only name the run's own objects).")
    tag = client.guard.run_tag
    planned = []
    for op in probe_operations(services, operation):
        req = probe_request(op, tag)
        try:
            p = client.plan(op.service, op.operation_id, path=req["path"], query=req["query"], body=req.get("body"), probe=True)
        except Exception as exc:  # noqa: BLE001 - every refusal is reported, never sent
            planned.append((op, None, f"refused: {exc}"))
            continue
        planned.append((op, p, ""))
    return planned


def run_operation_probes(target: Target, client: GenericClient, tokens: TokenProvider, services: list[str] | None = None,
                         operation: str | None = None, *, pause_s: float = 0.0, only: set[str] | None = None) -> list[Finding]:
    """only: operation keys to probe (e.g. the ones that did not pass in an earlier report); None = all."""
    import time

    from . import policy

    if target.tier != "safe":
        raise GuardError("Security checks run only in safe realms (qa1, qa2).")
    cfg = catalog.load("security")
    auth_fail = tuple(cfg["expected_auth_failure"])
    all_services = list(cfg["probes"])
    findings: list[Finding] = []
    for op, planned, reason in plan_operation_probes(client, services, operation):
        if only is not None and op.key not in only:
            continue
        if planned is None:
            findings.append(Finding("S1-S4 per operation", op.key, "skip", reason))
            continue
        public = policy.public(op)
        other = next(s for s in all_services if target.host_service(s) != target.host_service(op.service))
        for check, auth in zip(AUTH_PROBES, (None, "not-a-jwt", _unsigned_jwt(target), tokens.token(other))):
            try:
                res = _safe_call(client, planned, auth)
            except Exception as exc:  # noqa: BLE001 - one broken probe never stops the run (nothing was sent)
                findings.append(Finding(check, op.key, "warn", f"not sent: {type(exc).__name__}: {exc}"[:200]))
                continue
            if res is None:
                findings.append(Finding(check, op.key, "warn", "transport error"))
            elif public and res.status < 500:
                verdict = "pass" if 200 <= res.status < 300 else "warn"
                findings.append(Finding(check, op.key, verdict, f"HTTP {res.status} (public by design: verified-behavior {public})"))
            elif res.status in auth_fail:
                findings.append(Finding(check, op.key, "pass", f"HTTP {res.status}"))
            elif 200 <= res.status < 300:
                extra = " (a write: an object named with the run tag may exist; delete it)" if planned.kind != "read" else ""
                findings.append(Finding(check, op.key, "fail", f"HTTP {res.status} without a valid token{extra}"))
            elif res.status >= 500:
                findings.append(Finding(check, op.key, "fail", f"HTTP {res.status} instead of 401/403"))
            else:
                findings.append(Finding(check, op.key, "warn", f"HTTP {res.status} instead of 401/403 (rejected before auth: "
                                                               "route not matched or request validated first)"))
            if pause_s:
                time.sleep(pause_s)
    return findings


def summarize(findings: list[Finding]) -> str:
    lines = []
    for f in findings:
        mark = {"pass": "ok  ", "fail": "FAIL", "warn": "warn", "skip": "skip"}[f.verdict]
        lines.append(f"  {mark} {f.check:<32} {f.service:<10} {f.detail[:160]}")
    fails = sum(f.verdict == "fail" for f in findings)
    warns = sum(f.verdict == "warn" for f in findings)
    lines.append(f"\n{len(findings)} checks: {fails} fail, {warns} warn. Read-only: no data was written.")
    return "\n".join(lines)


def summarize_operations(findings: list[Finding]) -> str:
    """Per-operation probes: counts per service and check, then every finding that is not a pass."""
    counts: dict[tuple[str, str], dict[str, int]] = {}
    for f in findings:
        row = counts.setdefault((f.service.split(".", 1)[0], f.check), {"pass": 0, "fail": 0, "warn": 0, "skip": 0})
        row[f.verdict] += 1
    lines = [f"  {'service':<11}{'check':<32}{'pass':>6}{'fail':>6}{'warn':>6}{'skip':>6}"]
    for (service, check), row in sorted(counts.items()):
        lines.append(f"  {service:<11}{check:<32}{row['pass']:>6}{row['fail']:>6}{row['warn']:>6}{row['skip']:>6}")
    bad = [f for f in findings if f.verdict != "pass"]
    for f in bad[:60]:
        lines.append(f"  {f.verdict.upper():<5}{f.check:<30} {f.service:<45} {f.detail[:120]}")
    if len(bad) > 60:
        lines.append(f"  ... {len(bad) - 60} more (see the report)")
    fails = sum(f.verdict == "fail" for f in findings)
    lines.append(f"\n{len(findings)} probes: {fails} fail, {sum(f.verdict == 'warn' for f in findings)} warn. "
                 "No probe carried a valid token; every name in them carries the run tag.")
    return "\n".join(lines)


def other_account_provider(target: Target, http: Http, env) -> Callable[[], tuple[Target, TokenProvider]] | None:
    """The cross-tenant account: the first of catalog/security.yaml cross_tenant.other_accounts of another tenant, valid
    in the realm, that needs no approval before use (never an ask-before-every-use account: company-p,
    global-platform-qe, smoke-test). None when there is none."""
    from .target import ec_account
    from .tools.tenancy import account_policy

    cfg = catalog.load("security")["cross_tenant"]
    for name in cfg.get("other_accounts") or []:
        if name == target.service_account.name or account_policy(name).ask_before == "always":
            continue
        try:
            other = resolve_target(target.realm, suite="heavy" if ec_account(name) else "health", namespace=target.namespace,
                                   service_account=name, env=env)
        except GuardError:
            continue  # not valid in this realm (the EC accounts are qa2 only)
        if other.service_account.tenant_id == target.service_account.tenant_id:
            continue

        def make(other: Target = other) -> tuple[Target, TokenProvider]:
            return other, TokenProvider(other, http, dry_run=False, env=env)
        return make
    return None
