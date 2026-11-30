"""Cross-cutting read-only tools: health check, whoami and the leftover check of a session."""

from __future__ import annotations

from .. import leftovers as leftover_checks, manifests, openapi
from ..components import health_check
from ..identity import FIELDS, SOURCE
from .common import must
from .core import Param, ToolContext, ToolSpec, now_utc

HEALTH_OPS = tuple(manifests.load_all()["health_check"].operations)


def _health_check(ctx: ToolContext) -> None:
    target = ctx.client.target
    plan = health_check.build_plan(target)
    services = set(ctx.params["services"] or [])
    plan = [p for p in plan if not services or p.service in services]
    if not ctx.live:
        for item in plan:
            ctx.result.requests.append({"label": f"health:{item.service}", "request": f"{item.method} {item.url}",
                                        "expect": list(item.accepted)})
        return
    for r in health_check.run(target, ctx.client.http, ctx.client.tokens):
        if services and r.request.service not in services:
            continue
        if r.gap:  # an account gap: not sent, no result for the endpoint
            ctx.note(f"{r.request.service} skipped: account gap ({r.gap})")
            continue
        path = r.request.url.split("/api", 1)[1] if "/api" in r.request.url else r.request.url
        op = openapi.match_concrete(r.request.service, r.request.method, path.split("?", 1)[0])
        metric = {"when": now_utc(), "tool": ctx.spec.name, "invocation": ctx.invocation, "label": r.request.description,
                  "op": op.key if op else f"{r.request.service}.health", "method": r.request.method,
                  "route": op.path if op else r.request.url, "status": r.status, "ms": round(r.elapsed_ms, 1), "bytes": None,
                  "attempt": 1, "request_id": None, "error_id": None, "ok": r.ok, "known": bool(r.known_issue),
                  "note": r.error or (f"KNOWN {r.known_issue}" if r.known_issue else "")}
        ctx.result.calls.append(metric)
        ctx.session.append({"type": "call", **metric})
        ctx.check(f"health:{r.request.service}:{r.request.description}", r.ok or bool(r.known_issue),
                  f"{r.status} in {r.elapsed_ms:.0f} ms" + (f" (known: {r.known_issue})" if r.known_issue else "")
                  + (f" | {r.detail}" if r.detail and not r.ok else ""))


def _whoami(ctx: ToolContext) -> None:
    out = must(ctx, ctx.call("uom.getLoginInformation", expect=(200,)), "whoami")
    if out.dry or not isinstance(out.data, dict):
        return
    seen = {k: out.data.get(k) for k in FIELDS}
    sa = ctx.client.target.service_account
    ctx.output("identity", seen)
    ctx.output("source", SOURCE)
    for field_, cataloged, actual in (("tenant_id", sa.tenant_id, seen.get("tenantId")),
                                      ("environment_id", sa.environment_id, seen.get("environmentId"))):
        if cataloged:
            ctx.check(f"identity:{field_}", str(cataloged) == str(actual), f"catalog {cataloged}, the service sees {actual}")
        else:
            ctx.note(f"{field_} is not cataloged for {sa.name} in {ctx.client.target.realm}; the service sees {actual}: "
                     "record it with source and date in catalog/service-accounts.yaml")


def _leftovers(ctx: ToolContext) -> None:
    tag = ctx.params["run_tag"] or ctx.tag
    services = ctx.params["services"] or None
    if not ctx.live:
        for planned, kind in leftover_checks.plan(ctx.client, tag, services):
            ctx.result.requests.append({"label": f"leftovers:{kind}", "request": f"GET {planned.url}"})
        return
    checks = leftover_checks.run(ctx.client, tag, services)
    every = sorted({s for c in checks for s in c.found})
    target = ctx.client.target
    accepted = leftover_checks.accepted(tag, every, account=target.service_account.name, realm=target.realm)
    found = [s for s in every if s not in accepted]
    unsure = [c.call for c in checks if c.verdict in ("unknown", "error")]
    ctx.output("found", found)
    if accepted:
        ctx.output("accepted_permanent", accepted)
    ctx.output("inconclusive", unsure)
    ctx.output("checks", len(checks))
    ctx.check("leftovers:none", not found, f"{len(found)} object(s) carry {tag}: {', '.join(found[:20])}" if found else
              f"no object carries {tag} ({len(checks)} read-only checks)"
              + (f"; accepted permanent leftovers: {', '.join(sorted(accepted))}" if accepted else ""))
    if unsure:
        ctx.note(f"inconclusive checks: {', '.join(unsure)}")


TOOLS = [
    ToolSpec("health_check", "all", "Read-only health check of the six services (22 GETs; known failures and account gaps "
             "are reported, not failed).",
             "read", (Param("services", "array", "limit to these services", None, items="string"),),
             _health_check, operations=HEALTH_OPS, component="health_check", types=("smoke",)),
    ToolSpec("whoami", "uom", "Read-only: tenant and environment the services resolve for the session's account "
             "(uom GET /user-details; the token is never shown).",
             "read", (), _whoami, operations=("uom.getLoginInformation",), types=("smoke",)),
    ToolSpec("leftovers", "all", "Read-only: objects carrying the session's run tag (lists plus every name its ledger "
             "recorded). Must be 0 after a session; never deletes.",
             "read", (Param("run_tag", "string", "run tag to look for (default: this session's)", None),
                      Param("services", "array", "limit to these services", None, items="string")),
             _leftovers, operations=(), types=("e2e", "functional")),
]
