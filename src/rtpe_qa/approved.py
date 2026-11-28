"""Approved cleanups: one leftover object, deleted once, with the user's approval (user decision 2026-11-27).

The agent deletes only what it creates in the same run. When a run's own cleanup fails, the object stays (`rtpe-qa
leftovers` reports it) until the user approves that specific cleanup. The approval is recorded in
catalog/approved-cleanups.yaml: who approved and when, the exact object, its read and its delete. `rtpe-qa
approved-cleanup <id>` refuses anything that differs from the entry, then sends GET, exactly one DELETE (never retried)
and GET again, and writes the approval into the run report. An executed approval is never run again.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from . import catalog, openapi
from .generic import GenericClient, PlannedCall, object_params, tenant_wide
from .protected import RUN_TAG_RE, ProtectedDataError, protected_match
from .target import GuardError, Target

REQUIRED = ("id", "approved_by", "realm", "namespace", "tenant", "environment", "service_account", "suite", "run_tag",
            "object", "read", "delete")


def entries() -> dict[str, dict[str, Any]]:
    return {e["id"]: e for e in (catalog.load("approved-cleanups") or {}).get("approvals") or []}


def entry(approval_id: str) -> dict[str, Any]:
    found = entries().get(approval_id)
    if found is None:
        raise GuardError(f"No approval {approval_id!r} in catalog/approved-cleanups.yaml. A leftover is deleted only with "
                         "the user's approval of that specific cleanup (user decision 2026-11-27).")
    return found


def validate(e: dict[str, Any]) -> None:
    """Static checks (no network): one object of one earlier run, addressed exactly, by one single-object delete."""
    missing = [k for k in REQUIRED if not e.get(k)]
    if missing:
        raise GuardError(f"Approval {e.get('id')}: missing {', '.join(missing)}.")
    tag, name = e["run_tag"], e["object"]
    if not RUN_TAG_RE.fullmatch(tag) or tag not in name:
        raise ProtectedDataError(f"Approval {e['id']}: {name!r} does not carry the run tag {tag!r} of the run that created it.")
    hit = protected_match("object", name)
    if hit:
        raise ProtectedDataError(f"Approval {e['id']}: {name!r} belongs to a cataloged dataset (pattern {hit!r}).")
    for step, kind in (("read", "read"), ("delete", "delete")):
        service, _, op_id = str(e[step].get("call", "")).partition(".")
        op = openapi.find(service, op_id)
        if openapi.classify(op) != kind:
            raise GuardError(f"Approval {e['id']}: {op.key} is not a {kind}.")
        params = object_params(op)
        if not params or str((e[step].get("path") or {}).get(params[0])) != name:
            raise ProtectedDataError(f"Approval {e['id']}: {op.key} must address {name!r} itself ({params[0] if params else 'no object'}).")
        if kind == "delete" and (openapi.is_forbidden(op) or tenant_wide(op)):
            raise ProtectedDataError(f"Approval {e['id']}: {op.key} is a bulk or tenant-wide operation.")


def executed_runs(approval_id: str) -> list[str]:
    """Live approved-cleanup reports of this approval under runs/ (an approval covers one execution)."""
    from .report import runs_dir

    root = runs_dir()
    out = []
    for path in sorted(root.glob("*/approved-cleanup.json")) if root.is_dir() else []:
        rep = json.loads(path.read_text(encoding="utf-8"))
        if rep.get("live") and ((rep.get("data") or {}).get("approval") or {}).get("id") == approval_id:
            out.append(path.parent.name)
    return out


def check_target(e: dict[str, Any], target: Target) -> str:
    """Dynamic checks: not executed yet, the resolved target is the approved one, and the run's leftover check reported
    the object. Returns the evidence file."""
    from .report import runs_dir

    validate(e)
    done = executed_runs(e["id"])
    if e.get("executed") or done:
        raise GuardError(f"Approval {e['id']} was already executed ({e.get('executed') or done}): it covers one execution.")
    if target.tier != "safe":
        raise GuardError("Approved cleanups run only in safe realms.")
    sa = target.service_account
    actual = {"realm": target.realm, "namespace": target.namespace, "tenant": sa.tenant_id, "environment": sa.environment_id,
              "service_account": sa.name, "suite": target.suite}
    diff = [f"{k}: approved {e[k]}, resolved {v}" for k, v in actual.items() if str(e[k]) != str(v)]
    if diff:
        raise GuardError(f"The target differs from approval {e['id']}: " + "; ".join(diff))
    path = runs_dir() / e["run_tag"] / "leftovers.json"
    if not path.is_file():
        raise GuardError(f"No leftover report {path}: run `rtpe-qa leftovers --run-tag {e['run_tag']} --live` first.")
    rep = json.loads(path.read_text(encoding="utf-8"))
    found = {n for c in rep.get("data") or [] for n in c.get("found") or []}
    if not rep.get("live") or e["object"] not in found:
        raise GuardError(f"{e['object']} is not in the live leftover report of {e['run_tag']} ({path}).")
    return str(path)


def plan(e: dict[str, Any], client: GenericClient) -> list[tuple[str, PlannedCall]]:
    """The client's guard must be DataGuard.approved_cleanup(run_tag, [object]): it owns that name only."""
    def planned(step: str) -> PlannedCall:
        service, _, op_id = e[step]["call"].partition(".")
        return client.plan(service, op_id, path=e[step]["path"])

    read = planned("read")
    return [("read before", read), ("delete (once)", planned("delete")), ("read after", read)]


def _send(client: GenericClient, label: str, p: PlannedCall) -> dict[str, Any]:
    row = {"step": label, "call": p.operation.key, "method": p.operation.method, "url": p.url}
    try:
        res = client.call(p, max_chars=300)
    except httpx.HTTPError as exc:
        return {**row, "status": None, "elapsed_ms": None, "body": type(exc).__name__}
    return {**row, "status": res.status, "elapsed_ms": round(res.elapsed_ms), "body": res.body[:300]}


def run(e: dict[str, Any], client: GenericClient, steps: list[tuple[str, PlannedCall]]) -> tuple[bool, list[dict], str]:
    """GET; exactly one DELETE when the object exists; GET. Nothing is retried."""
    before = _send(client, *steps[0])
    if before["status"] == 404:
        return True, [before], "already absent before the delete: nothing was deleted"
    if before["status"] != 200:
        return False, [before], "the read before did not answer 200: nothing was deleted"
    deleted = _send(client, *steps[1])
    after = _send(client, *steps[2])
    ok = isinstance(deleted["status"], int) and 200 <= deleted["status"] < 300 and after["status"] == 404
    note = "deleted (DELETE 2xx, then 404)" if ok else (
        "NOT deleted: the object remains" if after["status"] == 200 else "result unclear: check with rtpe-qa leftovers")
    return ok, [before, deleted, after], note


def summarize(e: dict[str, Any], rows: list[dict], ok: bool, note: str) -> str:
    lines = [f"Approved cleanup {e['id']}: {e['object']} (run {e['run_tag']})", f"approved by: {e['approved_by']}", ""]
    for r in rows:
        lines.append(f"  {r['step']:<14} {r['status'] if r['status'] is not None else '-':>4} {r['elapsed_ms'] or 0:>6} ms  "
                     f"{r['method']} {r['url']}")
        if r["status"] not in (200, 204, 404):
            lines.append(f"                 {r['body'][:200]}")
    lines.append(f"\nResult: {'pass' if ok else 'fail'}: {note}. Not retried; the approval is used.")
    return "\n".join(lines)
