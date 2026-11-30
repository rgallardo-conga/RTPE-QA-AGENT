"""Approved cleanups: one leftover object, deleted once (user decisions 2026-11-27).

The agent deletes only what it creates in the same run. When a run's own cleanup fails, the object stays (`rtpe-qa
leftovers` reports it, read-only). A later invocation deletes it only through `rtpe-qa approved-cleanup`, with one of
two approvals:

- explicit: the user approved that specific object (an entry in catalog/approved-cleanups.yaml; `rtpe-qa
  approved-cleanup <id>`);
- standing (user decision 2026-11-27): the agent may do it without asking when the object's name carries a run tag and
  a run report of the agent records its successful create (`rtpe-qa approved-cleanup --standing --run-tag <tag>
  --object <name>`: the entry is built from that report, never from a list or a search).

Either way the code checks the run-report ledger: a live recipe report runs/<run tag>/recipe-*.json in which a write step
answered 2xx and registered the cleanup that addresses exactly that object (a recipe registers a cleanup only after the
step passed), or a live tool session's ledger (runs/<run tag>/ledger.jsonl) with a 2xx create of exactly that object
and its registered DELETE, by the same account and tenant; the approved DELETE is that registered cleanup. Only the
user's explicit approval also covers a create the session sent for exactly that object that got no HTTP answer (user
decision 2026-11-28, QA202611281739VPD5_CAT0): the DELETE is then the single-object DELETE of the tool's cleanup tool,
and the read before must find the object. Then GET, exactly one DELETE (never retried) and GET. The execution is
recorded in the catalog, and an object gets one attempt only, whatever the result.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import yaml

from . import catalog, openapi
from .generic import GenericClient, PlannedCall, object_params, tenant_wide
from .protected import RUN_TAG_RE, ProtectedDataError, protected_match
from .target import GuardError, Target

REQUIRED = ("id", "approved_by", "realm", "namespace", "tenant", "environment", "service_account", "suite", "run_tag",
            "object", "read", "delete")
STANDING = "standing approval (user decision 2026-11-27)"
HEADER = """\
# Approved cleanups of leftovers: objects of an agent run whose own cleanup failed. User decisions 2026-11-27: the agent
# deletes only what it creates in the same run; a leftover is deleted only through `rtpe-qa approved-cleanup`, with the
# user's explicit approval of that object (an entry below, added by hand) or the standing approval (the agent builds
# the entry from the run's own report). rtpe_qa.approved checks the run-report ledger either way: the name carries a run
# tag, a live recipe report (or tool-session ledger.jsonl) of that run records its successful create, and the DELETE is
# the cleanup that run registered (or the own route declared below for a child addressed through its parent). Only an
# explicit user approval also covers a create that got no HTTP answer (the session's ledger names the object it sent).
# GET, exactly one DELETE (never retried), GET; the code then records `executed` here. One attempt per object, whatever
# the result.
"""


def record_path() -> Path:
    return catalog.root() / "catalog" / "approved-cleanups.yaml"


def load_record(path: Path | None = None) -> dict[str, Any]:
    """The catalog, read from disk on every call (executions are written while the process runs)."""
    path = path or record_path()
    return (yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None) or {}


def dump(data: dict[str, Any]) -> str:
    ordered = {k: data[k] for k in ("standing", "own_routes", "approvals") if data.get(k) is not None}
    return HEADER + yaml.safe_dump(ordered, sort_keys=False, default_flow_style=False, width=120, allow_unicode=True)


def own_routes() -> list[dict[str, Any]]:
    """Declared own routes: an object its registered cleanup addressed through a parent (a hierarchy through its
    dimension) is deleted through its own route when the parent no longer answers for it."""
    return list(load_record().get("own_routes") or [])


def entries() -> dict[str, dict[str, Any]]:
    return {e["id"]: e for e in load_record().get("approvals") or []}


def entry(approval_id: str) -> dict[str, Any]:
    found = entries().get(approval_id)
    if found is None:
        raise GuardError(f"No approval {approval_id!r} in catalog/approved-cleanups.yaml. A leftover is deleted only with "
                         "the user's approval of that object, or under the standing approval (--standing).")
    return found


def validate(e: dict[str, Any]) -> None:
    """Static checks (no network): one run-tagged object, addressed exactly, by one single-object delete."""
    missing = [k for k in REQUIRED if not e.get(k)]
    if missing:
        raise GuardError(f"Approval {e.get('id')}: missing {', '.join(missing)}.")
    by = str(e["approved_by"])
    if not (by.startswith("user") or by == STANDING):
        raise GuardError(f"Approval {e['id']}: approved_by must be the user's approval or the {STANDING}.")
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
        if len(params) != 1 or not op.path.rstrip("/").endswith("{" + params[0] + "}"):
            raise ProtectedDataError(f"Approval {e['id']}: {op.key} ({op.path}) is not the route of {name!r} itself "
                                     "(a sub-resource or a child).")
        if kind == "delete" and (openapi.is_forbidden(op) or tenant_wide(op)):
            raise ProtectedDataError(f"Approval {e['id']}: {op.key} is a bulk or tenant-wide operation.")


# ------------------------------------------------------------------------------------------------ run-report ledger

def _params_from(op: openapi.Operation, path: str) -> dict[str, str] | None:
    names = op.path_params
    parts = re.split(r"\{[^}]+\}", op.path)
    pattern = "".join(re.escape(part) + (f"(?P<g{i}>[^/]+)" if i < len(names) else "") for i, part in enumerate(parts))
    m = re.fullmatch(pattern, path)
    return {n: unquote(m.group(f"g{i}")) for i, n in enumerate(names)} if m else None


def _api_path(url: str) -> str:
    path = urlsplit(url).path
    return path[len("/api"):] if path.startswith("/api/") else path


def _find(call: str) -> openapi.Operation | None:
    service, _, op_id = str(call or "").partition(".")
    try:
        return openapi.find(service, op_id)
    except KeyError:
        return None


def ledger(run_tag: str, obj: str, *, unanswered_ok: bool = False) -> dict[str, Any]:
    """Evidence that the agent created `obj` in run `run_tag`: a live recipe report runs/<run_tag>/recipe-*.json with a
    write step that answered 2xx and registered the cleanup (a DELETE) addressing exactly `obj`, either as its object or
    as the child a declared own route deletes. Returns the DELETE to send (`delete`, and `read` for an own route).
    Raises otherwise."""
    from .report import runs_dir

    if not RUN_TAG_RE.fullmatch(run_tag or "") or run_tag not in (obj or ""):
        raise ProtectedDataError(f"{obj!r} does not carry the run tag {run_tag!r}: only objects named with a run's tag are covered.")
    folder = runs_dir() / run_tag
    for path in sorted(folder.glob("recipe-*.json")) if folder.is_dir() else []:
        rep = json.loads(path.read_text(encoding="utf-8"))
        if not rep.get("live"):
            continue
        rows = [r for r in rep.get("data") or [] if isinstance(r, dict)]
        for row in rows:
            name = str(row.get("step", ""))
            op = _find(row.get("call"))
            if not row.get("cleanup") or not name.startswith("cleanup ") or not row.get("url") or op is None or op.method != "DELETE":
                continue
            params = _params_from(op, _api_path(row["url"]))
            first = object_params(op)
            if (not params or not first or params.get(first[-1]) != obj
                    or not op.path.rstrip("/").endswith("{" + first[-1] + "}")):  # it deletes the object its route ends with
                continue
            own = next((r for r in own_routes() if r["cleanup"] == op.key and r["param"] == first[-1]), None)
            if own is not None:
                route: dict[str, Any] = {"delete": {"call": own["delete"], "path": {own["path_param"]: obj}},
                                         "read": {"call": own["read"], "path": {own["path_param"]: obj}}, "own_route": own["why"]}
            elif len(first) == 1:
                route = {"delete": {"call": op.key, "path": params}}
            else:
                continue  # a child addressed through its parent, without a declared own route
            for step in rows:
                status, creator = step.get("status"), _find(step.get("call"))
                if (step.get("cleanup") or step.get("step") != name[len("cleanup "):] or creator is None
                        or openapi.classify(creator) == "read" or not isinstance(status, int) or not 200 <= status < 300):
                    continue
                return {"report": f"runs/{run_tag}/{path.name}", "kind": rep.get("kind"), "when_utc": rep.get("when_utc"),
                        "step": step["step"], "call": creator.key, "status": status,
                        "cleanup": {"call": op.key, "path": params, "status": row.get("status")}, **route,
                        "who": rep.get("who") or {}, "where": rep.get("where") or {}}
    found = _session_evidence(run_tag, obj, unanswered_ok)
    if found is not None:
        return found
    raise ProtectedDataError(
        f"{obj}: no live run report of {run_tag} (runs/{run_tag}/recipe-*.json, or the tool session's ledger.jsonl) records "
        "its successful create by the agent (a 2xx write that registered the cleanup of exactly this object)"
        + ("" if unanswered_ok else "; a create that got no answer is covered only by the user's explicit approval")
        + ". Nothing else is ever covered.")


def _session_evidence(run_tag: str, obj: str, unanswered_ok: bool) -> dict[str, Any] | None:
    """Evidence from a live tool session of `run_tag` (runs/<tag>/session.json and ledger.jsonl):
    - a 2xx create of exactly `obj` that registered its DELETE (the ledger's `delete`);
    - only with the user's explicit approval (unanswered_ok): a create the session sent for exactly `obj` (the tool's
      parameters name it) that got no HTTP answer; the DELETE is the single-object DELETE of that tool's cleanup tool.
    The account, tenant and environment are the session's."""
    from .report import runs_dir
    from .tools import registry

    folder = runs_dir() / run_tag
    meta_path, ledger_path = folder / "session.json", folder / "ledger.jsonl"
    if not (meta_path.is_file() and ledger_path.is_file()):
        return None
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if not meta.get("live"):
        return None
    records = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    records = [r for r in records if not r.get("planned")]
    renames = [r for r in records if r.get("type") == "rename" and r.get("kind") in ("dimension", "lookup_table")]

    def now(kind: str, name: str) -> str:  # the name the object has after the session's renames
        for r in renames:
            if r.get("kind") == kind and r.get("name") == name:
                name = r.get("new")
        return name

    base = {"report": f"runs/{run_tag}/ledger.jsonl", "kind": "tools-session",
            "who": {"service_account": meta.get("account"), "service_account_id": meta.get("account_id"),
                    "tenant": meta.get("tenant_id"), "environment": meta.get("environment_id")},
            "where": {"realm": meta.get("realm"), "namespace": meta.get("namespace"), "suite": meta.get("suite")}}
    for rec in records:
        status = rec.get("status")
        if (rec.get("type") != "create" or not rec.get("delete") or now(rec.get("kind", ""), rec.get("name", "")) != obj
                or not isinstance(status, int) or not 200 <= status < 300):
            continue
        old = rec.get("name")
        delete = {"call": rec["delete"]["call"],
                  "path": {k: obj if v == old else str(v) for k, v in (rec["delete"].get("path") or {}).items()}}
        tried = next((d for d in records if d.get("type") == "delete" and d.get("name") == obj), None)
        return {**base, "when_utc": rec.get("when"), "step": rec.get("tool"), "call": rec.get("op"), "status": status,
                "cleanup": {**delete, "status": tried.get("status") if tried else None}, "delete": delete}
    if not unanswered_ok:
        return None
    tools = registry.tools()
    for rec in records:
        spec = tools.get(str(rec.get("tool")))
        if (rec.get("type") != "tool" or spec is None or spec.side_effect != "write-own" or not spec.cleanup
                or obj not in [str(v) for v in (rec.get("params") or {}).values()]):
            continue
        sent = [c for c in records if c.get("type") == "call" and c.get("tool") == rec["tool"]
                and c.get("invocation") == rec.get("invocation") and c.get("status") is None and c.get("method") == "POST"]
        deletes = [op for op in (openapi.find(*k.split(".", 1)) for k in tools[spec.cleanup].operations)
                   if op.method == "DELETE" and len(object_params(op)) == 1]
        if not sent or len(deletes) != 1:
            continue
        delete = {"call": deletes[0].key, "path": {object_params(deletes[0])[0]: obj}}
        return {**base, "when_utc": sent[0].get("when"), "step": rec["tool"], "call": sent[0].get("op"), "status": None,
                "unanswered": sent[0].get("note") or "no HTTP answer", "cleanup": {**delete, "status": None}, "delete": delete}
    return None


def attempts(obj: str) -> list[str]:
    """Earlier approved-cleanup attempts on this object: executed catalog entries and live reports under runs/."""
    from .report import runs_dir

    out = [f"catalog/approved-cleanups.yaml {e['id']}" for e in entries().values() if e.get("object") == obj and e.get("executed")]
    root = runs_dir()
    for path in sorted(root.glob("*/approved-cleanup.json")) if root.is_dir() else []:
        rep = json.loads(path.read_text(encoding="utf-8"))
        if rep.get("live") and ((rep.get("data") or {}).get("approval") or {}).get("object") == obj:
            out.append(f"runs/{path.parent.name}")
    return out


def standing_entry(run_tag: str, obj: str) -> dict[str, Any]:
    """The entry of a standing-approval cleanup, built only from the run's own report (never from a list or a search)."""
    ev = ledger(run_tag, obj)
    delete = openapi.find(*ev["delete"]["call"].split(".", 1))
    if ev.get("read"):
        read = openapi.find(*ev["read"]["call"].split(".", 1))
    else:
        read = next((o for o in openapi.load_operations()
                     if o.service == delete.service and o.method == "GET" and o.path == delete.path), None)
    if read is None:
        raise GuardError(f"{delete.key}: no GET on the same route to read {obj} before and after the delete.")
    who, where = ev["who"], ev["where"]
    route = f"; own route: {ev['own_route']}" if ev.get("own_route") else ""
    return {
        "id": f"standing-{obj}",
        "approved_by": STANDING,
        "reason": f"the cleanup of run {run_tag} ({ev['kind']}) failed or answered 404 while the object remained; "
                  f"{ev['report']} records the create (step {ev['step']}, {ev['call']}, {ev['status']}){route}",
        "realm": where.get("realm"), "namespace": where.get("namespace"), "tenant": who.get("tenant"),
        "environment": who.get("environment"), "service_account": who.get("service_account"), "suite": where.get("suite"),
        "run_tag": run_tag, "object": obj,
        "read": {"call": read.key, "path": dict(ev["delete"]["path"])},
        "delete": {"call": delete.key, "path": dict(ev["delete"]["path"])},
    }


def check_target(e: dict[str, Any], target: Target) -> dict[str, Any]:
    """Dynamic checks: the object's first attempt, the approved target, the run-report ledger (the DELETE is the cleanup
    the run registered, by the same account and tenant) and the run's live leftover report. Returns the evidence."""
    from .report import runs_dir

    validate(e)
    done = attempts(e["object"])
    if done:
        raise GuardError(f"{e['object']} already had its one cleanup attempt ({', '.join(done)}): it is never tried again.")
    if target.tier != "safe":
        raise GuardError("Approved cleanups run only in safe realms.")
    sa = target.service_account
    actual = {"realm": target.realm, "namespace": target.namespace, "tenant": sa.tenant_id, "environment": sa.environment_id,
              "service_account": sa.name, "suite": target.suite}
    diff = [f"{k}: approved {e[k]}, resolved {v}" for k, v in actual.items() if str(e[k]) != str(v)]
    if diff:
        raise GuardError(f"The target differs from approval {e['id']}: " + "; ".join(diff))
    ev = ledger(e["run_tag"], e["object"], unanswered_ok=str(e["approved_by"]).startswith("user"))
    want = {"call": e["delete"]["call"], "path": {k: str(v) for k, v in (e["delete"].get("path") or {}).items()}}
    if want != ev["delete"]:
        raise ProtectedDataError(f"Approval {e['id']}: the DELETE must be the cleanup run {e['run_tag']} registered for "
                                 f"{e['object']} (or its declared own route): {ev['delete']['call']} {ev['delete']['path']} "
                                 f"({ev['report']}).")
    who = ev["who"]
    if (who.get("service_account"), who.get("tenant"), who.get("environment")) != (e["service_account"], e["tenant"], e["environment"]):
        raise GuardError(f"Approval {e['id']}: {e['object']} was created by {who.get('service_account')} in tenant "
                         f"{who.get('tenant')}, environment {who.get('environment')} ({ev['report']}).")
    path = runs_dir() / e["run_tag"] / "leftovers.json"
    if not path.is_file():
        raise GuardError(f"No leftover report {path}: run `rtpe-qa leftovers --run-tag {e['run_tag']} --live` first.")
    rep = json.loads(path.read_text(encoding="utf-8"))
    found = {n for c in rep.get("data") or [] for n in c.get("found") or []}
    if not rep.get("live") or e["object"] not in found:
        raise GuardError(f"{e['object']} is not in the live leftover report of {e['run_tag']} ({path}).")
    return {"ledger": ev, "leftovers": f"runs/{e['run_tag']}/leftovers.json"}


# ------------------------------------------------------------------------------------------------ execution

def plan(e: dict[str, Any], client: GenericClient) -> list[tuple[str, PlannedCall]]:
    """The client's guard must be DataGuard.approved_cleanup(run_tag, [object]): it owns that name only. The reads ask
    for the strongest consistency the operation declares (qa2 2026-11-28: a default-consistency read 0.1 s after a 204
    still saw the object)."""
    def planned(step: str) -> PlannedCall:
        service, _, op_id = e[step]["call"].partition(".")
        op = openapi.find(service, op_id)
        headers = {p.name: "HIGHEST" for p in op.params if p.where == "header" and p.name.lower().endswith("-consistency")}
        return client.plan(service, op_id, path=e[step]["path"], headers=headers if step == "read" else None)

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


def record_execution(e: dict[str, Any], testid: str, rows: list[dict], ok: bool, note: str,
                     path: Path | None = None) -> Path:
    """Write `executed` into the entry (standing entries are added): the object gets no further attempt."""
    path = path or record_path()
    data = load_record(path)
    approvals = data.setdefault("approvals", [])
    requests = []
    for r in rows:
        status = r["status"] if r["status"] is not None else r["body"]
        line = f"{r['step']}: {status}" + (f" after {r['elapsed_ms']} ms" if r["method"] == "DELETE" and r.get("elapsed_ms") else "")
        if r["status"] not in (200, 204, 404):
            line += f" | {str(r['body'])[:160]}"
        requests.append(line)
    executed = {"testid": testid, "when_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "requests": requests, "result": f"{'pass' if ok else 'fail'}: {note}"}
    for existing in approvals:
        if existing.get("id") == e["id"]:
            existing["executed"] = executed
            break
    else:
        approvals.append({**{k: v for k, v in e.items() if k != "executed"}, "executed": executed})
    path.write_text(dump(data), encoding="utf-8", newline="\n")
    return path


def summarize(e: dict[str, Any], rows: list[dict], ok: bool, note: str) -> str:
    lines = [f"Approved cleanup {e['id']}: {e['object']} (run {e['run_tag']})", f"approved by: {e['approved_by']}", ""]
    for r in rows:
        lines.append(f"  {r['step']:<14} {r['status'] if r['status'] is not None else '-':>4} {r['elapsed_ms'] or 0:>6} ms  "
                     f"{r['method']} {r['url']}")
        if r["status"] not in (200, 204, 404):
            lines.append(f"                 {r['body'][:200]}")
    lines.append(f"\nResult: {'pass' if ok else 'fail'}: {note}. Not retried; {e['object']} gets no further attempt.")
    return "\n".join(lines)
