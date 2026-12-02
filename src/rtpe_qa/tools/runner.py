"""Runs tools inside sessions and closes sessions (cleanup, leftovers, report.json / report.md / metrics.csv)."""

from __future__ import annotations

import csv
import io
import json
import os
import time
from typing import Any, Callable, Mapping

from .. import pause, routing
from ..auth import TOKEN_PATH, AuthError
from ..http import DryRunViolation, Http
from ..protected import ProtectedDataError
from ..redact import redact_object
from ..target import GuardError, ec_account
from . import registry, tenancy
from .core import READY_PREFIX, ToolContext, ToolError, ToolFailure, ToolResult, now_utc, summarize_calls
from .session import CLOSED, Session, release_lock


def _invocation(session: Session) -> int:
    return len(session.ledger().tools()) + 1


def execute(name: str, raw: Mapping[str, Any] | None, *, session: Session, live: bool, env: Mapping[str, str] | None = None,
            http: Http | None = None, sleep: Callable[[float], None] = time.sleep) -> ToolResult:
    """Run one tool in a session. live=False plans it (exact requests, nothing sent). Never raises for a refusal or a
    failure: the result says refused / fail with the reason.

    Time is reported apart (coordinator 2026-11-28): wall_ms (the whole tool), service_ms (HTTP time of the RTPE calls),
    auth_ms (token requests), wait_ms (backoff between reads) and local_ms (the rest: process-local work such as loading
    the specs), so tool and session metrics measure the services."""
    env = os.environ if env is None else env
    started = time.perf_counter()
    result = ToolResult(name, session.tag, live, where=session.where(), params=dict(raw or {}))
    ctx: ToolContext | None = None
    client = None
    first_call = 0
    try:
        spec = registry.get(name)
        params = spec.bind(dict(raw or {}))
        if session.closed:
            raise GuardError(f"Session {session.tag} is closed: open a new session.")
        client = session.client(live=live, env=env, http=http)
        first_call = len(client.http.calls)
        tenancy.check_tool(spec.name, spec.side_effect, spec.ec_only, client.target, session.meta.get("approval"),
                           consumer=session.tag)
        if spec.side_effect != "read":  # smoke-only realms (qa1): little data per tool call, dry runs included
            sizes = {p.name: len(params[p.name]) for p in spec.params if isinstance(params.get(p.name), (list, dict))}
            sizes.update({p.name: int(params[p.name]) for p in spec.params
                          if p.name == "count" and isinstance(params.get(p.name), int)})
            pause.check_sizes(client.target.realm, spec.name, sizes)
        ctx = ToolContext(spec, params, session, client, live, _invocation(session), sleep=sleep)
        result = ctx.result
        try:  # the session's approval and this tool are what the approval gate (rtpe_qa.auth.authorize) checks
            with tenancy.live_use(f"tool:{spec.name}", session.meta.get("approval"), consumer=session.tag):
                spec.run(ctx)
        finally:
            if http is None:
                client.http.close()
        if live:
            result.status = "ok" if all(c["ok"] for c in result.checks) else "fail"
        else:
            result.status = "planned"
    except (GuardError, ProtectedDataError, ToolError) as exc:
        result.status, result.error = "refused", str(exc)
    except ToolFailure as exc:
        result.status, result.error = "fail", str(exc)
    except AuthError as exc:
        result.status, result.error = "fail", f"auth: {exc}"
    except DryRunViolation as exc:  # a code path that is not dry-run aware: never sends, reported as a bug
        result.status, result.error = "refused", f"internal: {exc}"
    wall = round((time.perf_counter() - started) * 1000)
    records = client.http.calls[first_call:] if client is not None else []
    auth = round(sum(r.elapsed_ms for r in records if r.url.endswith(TOKEN_PATH)))
    service = round(sum(r.elapsed_ms for r in records if not r.url.endswith(TOKEN_PATH)))
    wait = round(ctx.waited_ms) if ctx else 0
    timing = {"wall_ms": wall, "service_ms": service, "auth_ms": auth, "wait_ms": wait,
              "local_ms": max(0, wall - service - auth - wait)}
    result.metrics = {"duration_ms": wall, **timing, **summarize_calls(result.calls),
                      "time_to_consistency_ms": dict(ctx.ttc) if ctx else {}}
    if result.status != "refused" or ctx is not None:
        session.append({"type": "tool", "when": now_utc(), "tool": name, "invocation": ctx.invocation if ctx else None,
                        "status": result.status, "duration_ms": wall, **timing, "params": redact_object(result.params),
                        "ttc_ms": result.metrics["time_to_consistency_ms"], "error": result.error,
                        "checks": [c for c in result.checks if not c["ok"]], "planned": not live})
    return result


# ------------------------------------------------------------------------------------------------ close

def close(session: Session, *, live: bool, env: Mapping[str, str] | None = None, http: Http | None = None,
          sleep: Callable[[float], None] = time.sleep, leftovers: bool = True, settle_s: float = 240.0) -> dict[str, Any]:
    """Clean up what the session created (reverse creation order = reverse dependency order), check leftovers
    (read-only, must be 0) and write the report. A cleanup that fails is reported, never retried here: the object
    follows the approved-cleanup flow (user decisions 2026-11-27).
    When every object the check finds is one this session deleted (2xx) and already read as gone, the services are still
    converging (deleted dimensions and methods answer 200 again for minutes, qa2 2026-11-28): the check is repeated,
    read-only, for up to settle_s seconds and the time to converge is reported."""
    if session.closed:
        raise GuardError(f"Session {session.tag} is already closed.")
    if live and not session.live:
        raise GuardError(f"Session {session.tag} is a dry session: `session close` without --live plans its cleanup.")
    ledger = session.ledger()
    cleanups: list[ToolResult] = []
    for rec in ledger.pending():
        if ledger.attempted(rec):
            continue
        cleanups.append(execute(rec["cleanup"]["tool"], rec["cleanup"]["params"], session=session, live=live, env=env,
                                http=http, sleep=sleep))
    # a session that created nothing has nothing to leave over: no read is sent for it (an approval that covers only
    # some reads stays exact)
    leftovers = leftovers and bool(ledger.creates())
    check = execute("leftovers", {}, session=session, live=live, env=env, http=http, sleep=sleep) if leftovers else None
    settle: dict[str, Any] = {}
    if live and check is not None and check.outputs.get("found"):
        first = sorted(check.outputs["found"])
        deleted = {r["name"] for r in session.ledger().deletes() if r.get("gone") and isinstance(r.get("status"), int)
                   and 200 <= r["status"] < 300}
        if set(first) & deleted:  # wait only for what this session deleted; anything else stays a leftover
            waited, delay = 0.0, 30.0
            while set(check.outputs.get("found") or []) & deleted and waited + delay <= settle_s:
                sleep(delay)
                waited += delay
                check = execute("leftovers", {}, session=session, live=live, env=env, http=http, sleep=sleep)
                delay = min(delay * 2, 120.0)
            settle = {"seen_after_delete": sorted(set(first) & deleted), "waited_s": waited,
                      "converged": not set(check.outputs.get("found") or []) & deleted}
    if not live:
        if not session.live:  # a dry session sent nothing and holds nothing: closing it only plans, then ends it
            session.meta.update(state=CLOSED, closed_utc=now_utc())
            session.save()
            session.append({"type": "close", "when": session.meta["closed_utc"], "planned": True})
        return {"session": session.tag, "live": False, "planned_cleanups": [c.as_dict() for c in cleanups],
                "leftovers": check.as_dict() if check else None}
    session.meta.update(state=CLOSED, closed_utc=now_utc())
    session.save()
    if ec_account(session.meta["account"]):
        release_lock(session.meta["account"], session.tag)
    session.append({"type": "close", "when": session.meta["closed_utc"]})
    report = build_report(session, cleanups, check)
    if settle:
        report["leftovers"]["settle"] = settle
        report["result"] = "fail" if check is not None and check.outputs.get("found") else report["result"]
    write_report(session, report)
    return report


def call_verdicts(calls: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
    """Per operation and tool, the worst answer of the session (what `rtpe-qa verified --record` keeps). A call the tool
    sent again (attempt 2, 3...: a documented retryable answer such as 409 DIM-001010) counts by its last attempt."""
    final: list[dict[str, Any]] = []
    index: dict[tuple, int] = {}
    for c in calls:
        key = (c.get("invocation"), c.get("op"), c.get("label"))
        if (c.get("attempt") or 1) > 1 and key in index:
            final[index[key]] = c
        else:
            index[key] = len(final)
            final.append(c)
    order = {"pass": 0, "known": 1, "fail": 2}
    verdicts: dict[tuple[str, str], str] = {}
    for c in final:
        if c.get("ok") is None or not c.get("op") or "." not in c["op"]:
            continue
        key = (c["op"], c["tool"])
        verdict = "pass" if c["ok"] else ("known" if c.get("known") else "fail")
        if key not in verdicts or order[verdict] > order[verdicts[key]]:
            verdicts[key] = verdict
    return verdicts


def build_report(session: Session, cleanups: list[ToolResult] | None = None, check: ToolResult | None = None) -> dict[str, Any]:
    ledger = session.ledger()
    calls = ledger.calls()
    tools = [t for t in ledger.tools() if not t.get("planned")]
    failed_cleanups = [c for c in cleanups or [] if c.status != "ok"]
    found = (check.outputs.get("found") if check else None) or []
    work = [t for t in tools if t["tool"] != "leftovers"]  # leftovers are judged by the final check (`found`)
    remaining = [{"kind": r["kind"], "name": r["name"]} for r in ledger.failed()]
    ttc: dict[str, list[int]] = {}
    for t in tools:
        for service, ms in (t.get("ttc_ms") or {}).items():
            ttc.setdefault(service, []).append(ms)
    started, ended = session.meta.get("opened_utc"), session.meta.get("closed_utc")
    seconds = _seconds(started, ended)
    working = [c for c in calls if not str(c.get("label", "")).startswith(READY_PREFIX)]
    m = session.meta
    verdicts = call_verdicts(calls)
    return {
        "testid": session.tag, "session": session.tag, "kind": "tools-session", "live": session.live,
        "when_utc": ended or now_utc(), "where": session.where(),
        "serving": m.get("serving") or routing.serving(m["realm"], m["namespace"], origin_="local",
                                                      tenant=m.get("tenant_id"), environment=m.get("environment_id")).as_dict(),
        "who": {"service_account": m["account"], "service_account_id": m["account_id"], "tenant": m["tenant_id"],
                "environment": m["environment_id"]},
        "approval": session.meta.get("approval"), "purpose": session.meta.get("purpose"),
        "result": "pass" if all(t["status"] == "ok" for t in work) and not failed_cleanups and not found else "fail",
        "tools": {"run": len(tools), "ok": sum(t["status"] == "ok" for t in tools),
                  "fail": sum(t["status"] == "fail" for t in tools), "refused": sum(t["status"] == "refused" for t in tools),
                  "list": [{k: t.get(k) for k in ("tool", "status", "wall_ms", "service_ms", "auth_ms", "wait_ms", "local_ms",
                                                  "ttc_ms", "error")} for t in tools]},
        "created": [{k: r.get(k) for k in ("kind", "name", "id", "tool", "status")} | ({"count": len(r["names"])} if r.get("names") else {})
                    for r in ledger.creates()],
        "deleted": [{k: r.get(k) for k in ("kind", "name", "status", "gone", "ms", "error_id")} for r in ledger.deletes()],
        "cleanup": {"run": len(cleanups or []), "failed": [c.as_dict() for c in failed_cleanups]},
        "leftovers": {"found": found, "objects_not_gone": remaining, "checks": check.outputs.get("checks") if check else None,
                      **({"accepted_permanent": check.outputs["accepted_permanent"]}
                         if check and check.outputs.get("accepted_permanent") else {})},
        "metrics": {**summarize_calls(calls), "duration_s": seconds,
                    "throughput_rps": round(len(working) / seconds, 3) if seconds else None,
                    "time_ms": {k: sum(int(t.get(k) or 0) for t in tools)
                                for k in ("wall_ms", "service_ms", "auth_ms", "wait_ms", "local_ms")},
                    "time_to_consistency_ms": {s: {"n": len(v), "max": max(v), "avg": round(sum(v) / len(v))} for s, v in ttc.items()}},
        "evidence": {"error_ids": sorted({c["error_id"] for c in calls if c.get("error_id")}),
                     "request_ids_5xx": sorted({c["request_id"] for c in calls if c.get("request_id") and (c.get("status") or 0) >= 500})},
        "data": [{"op": op, "tool": tool, "verdict": v} for (op, tool), v in sorted(verdicts.items())],
    }


def _seconds(start: str | None, end: str | None) -> float | None:
    from datetime import datetime

    if not start or not end:
        return None
    try:
        return round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds(), 1)
    except ValueError:
        return None


def write_report(session: Session, report: dict[str, Any]) -> None:
    folder = session.folder
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "report.json").write_text(json.dumps(redact_object(report), indent=2, default=str), encoding="utf-8")
    (folder / "report.md").write_text(report_markdown(report), encoding="utf-8")
    (folder / "metrics.csv").write_text(metrics_csv(session.ledger().calls()), encoding="utf-8")


def metrics_csv(calls: list[dict[str, Any]]) -> str:
    cols = ("when", "tool", "invocation", "label", "op", "method", "status", "ms", "bytes", "attempt", "request_id", "error_id", "note")
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(cols)
    for c in calls:
        writer.writerow([c.get(k, "") if c.get(k) is not None else "" for k in cols])
    return buf.getvalue()


def report_markdown(r: dict[str, Any]) -> str:
    w = r["where"]
    m = r["metrics"]
    s = r.get("serving") or {}
    served = (f"{s.get('cluster')} {s.get('namespace')} ({s.get('basis')}; from "
              f"{routing.ORIGINS.get(s.get('origin', ''), s.get('origin'))})" if s.get("cluster") else "unknown")
    lines = [f"# Session {r['session']}", "",
             f"- Where: {w['realm']} ({w['cloud']}), {w['namespace']}; account {w['account']} ({w['account_id']}); "
             f"tenant {w['tenant_id']}, environment {w['environment_id']}",
             f"- Served by: {served}",
             f"- Result: {r['result']} ({r['tools']['ok']}/{r['tools']['run']} tools ok, {r['tools']['fail']} failed, "
             f"{r['tools']['refused']} refused)",
             f"- Cleanup: {r['cleanup']['run']} run, {len(r['cleanup']['failed'])} failed; leftovers found: "
             f"{len(r['leftovers']['found'])}; objects not gone: {len(r['leftovers']['objects_not_gone'])}",
             f"- Calls: {m['calls']} ({m['retries']} retries, {m['readiness_reads']} readiness reads), error rate "
             f"{m['error_rate']:.2%}, duration {m.get('duration_s')} s, throughput {m.get('throughput_rps')} rps",
             "- Time in tools (ms): " + ", ".join(f"{k[:-3]} {v}" for k, v in (m.get("time_ms") or {}).items())
             + " (service = HTTP time of the RTPE calls; local = process work such as loading the specs)", "",
             "## Tools", "", "| tool | status | wall ms | service ms | local ms | time to consistency (ms) | error |",
             "|---|---|---:|---:|---:|---|---|"]
    for t in r["tools"]["list"]:
        ttc = ", ".join(f"{k} {v}" for k, v in (t.get("ttc_ms") or {}).items())
        lines.append(f"| {t['tool']} | {t['status']} | {t.get('wall_ms') or ''} | {t.get('service_ms') or ''} | "
                     f"{t.get('local_ms') or ''} | {ttc} | {(t.get('error') or '')[:120]} |")
    lines += ["", "## Latency per operation (ms)", "", "| operation | n | p50 | p90 | p95 | p99 | max |", "|---|---:|---:|---:|---:|---:|---:|"]
    for op, s in m["operations"].items():
        lines.append(f"| {op} | {s['n']} | {s['p50']} | {s['p90']} | {s['p95']} | {s['p99']} | {s['max']} |")
    if m.get("time_to_consistency_ms"):
        lines += ["", "## Time to consistency (ms)", "", "| service | n | avg | max |", "|---|---:|---:|---:|"]
        for service, s in m["time_to_consistency_ms"].items():
            lines.append(f"| {service} | {s['n']} | {s['avg']} | {s['max']} |")
    if r["evidence"]["error_ids"] or r["evidence"]["request_ids_5xx"]:
        lines += ["", f"Error ids: {', '.join(r['evidence']['error_ids'])}",
                  f"Request ids of 5xx: {', '.join(r['evidence']['request_ids_5xx'])}"]
    if r["leftovers"]["found"] or r["leftovers"]["objects_not_gone"]:
        lines += ["", "Leftovers stay in place: deleting them needs the approved-cleanup flow (user decisions 2026-11-27)."]
    for name, why in (r["leftovers"].get("accepted_permanent") or {}).items():
        lines += ["", f"Accepted permanent leftover (not a failure): {name}: {why}"]
    settle = r["leftovers"].get("settle")
    if settle:
        lines += ["", f"Convergence: {', '.join(settle['seen_after_delete'])} answered again after their delete (2xx) and a "
                      f"404; read-only re-checks for {settle['waited_s']:.0f} s: "
                      + ("converged." if settle["converged"] else "NOT converged (leftovers above).")]
    return "\n".join(lines) + "\n"
