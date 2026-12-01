"""Cross-cutting read-only tools: health check, whoami and the leftover check of a session."""

from __future__ import annotations

import re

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


WHOAMI = {"user-details": "uom.getLoginInformation", "uom": "uom.getUser", "prontoui": "prontoui.getUser"}
_ID_FIELD = re.compile(r"(?i)^(tenant|environment)[-_]?id$")


def _whoami(ctx: ToolContext) -> None:
    """What a service resolves from the session's token. user-details: tenant and environment (ids and names); the /user
    routes of uom and prontoui: only the answer's keys and its tenant and environment ids (the user's own details, such
    as names or e-mail addresses, are never output)."""
    source = ctx.params["source"]
    out = must(ctx, ctx.call(WHOAMI[source], expect=(200,)), "whoami")
    if out.dry or not isinstance(out.data, dict):
        return
    if source == "user-details":
        seen = {k: out.data.get(k) for k in FIELDS}
        ctx.output("source", SOURCE)
    else:
        seen = {k: v for k, v in out.data.items() if _ID_FIELD.match(str(k)) and isinstance(v, (str, int))}
        ctx.output("keys", sorted(str(k) for k in out.data)[:40])
        ctx.output("source", f"{WHOAMI[source]} (rtpe-qa whoami source={source} --live)")
    sa = ctx.client.target.service_account
    ctx.output("identity", seen)
    lowered = {str(k).lower().replace("_", "").replace("-", ""): v for k, v in seen.items()}
    for field_, cataloged, actual in (("tenant_id", sa.tenant_id, lowered.get("tenantid")),
                                      ("environment_id", sa.environment_id, lowered.get("environmentid"))):
        if actual is None and source != "user-details":
            continue  # this route does not say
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
    ToolSpec("whoami", "uom", "Read-only: tenant and environment the services resolve for the session's account (uom GET "
             "/user-details; or the /user route of uom or prontoui: its keys and ids only, never personal details; the "
             "token is never shown).",
             "read", (Param("source", "string", "which route answers: user-details (uom), uom (/user) or prontoui (/user)",
                            "user-details", enum=tuple(WHOAMI)),),
             _whoami, operations=tuple(WHOAMI.values()), types=("smoke",)),
    ToolSpec("leftovers", "all", "Read-only: objects carrying the session's run tag (lists plus every name its ledger "
             "recorded). Must be 0 after a session; never deletes.",
             "read", (Param("run_tag", "string", "run tag to look for (default: this session's)", None),
                      Param("services", "array", "limit to these services", None, items="string")),
             _leftovers, operations=(), types=("e2e", "functional")),
]
