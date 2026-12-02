"""Replay an earlier tool session's calls in a new session (rtpe-qa session replay).

Coordinator instruction 2026-12-02 (validate qa2usc with the EC accounts' own run-tagged data, every eligible endpoint
with its own tool): the scenarios that validated the tools on one cluster and tenant are run again, unchanged, on
another. The earlier session's tool calls run in their order, with its run tag replaced by the new session's, through the
same guards, policies, ledger and cleanup as `rtpe-qa tool`. Never replayed:
- calls the earlier session only planned (dry run) or that its guards refused;
- a failed call the earlier session ran again with the same parameters (the later one is replayed);
- calls whose parameters name a cataloged dataset object (catalog/datasets.yaml protected names) after the value map:
  datasets are read-only and belong to their tenant, so they are never used on another tenant;
- the tools in `skip`.
`value_map` replaces exact values first (e.g. a dataset currency used only as a record value -> the new tenant's own).
"""

from __future__ import annotations

import json
from typing import Any, Callable, Mapping

from ..protected import RUN_TAG_RE, protected_match
from ..report import runs_dir
from ..target import GuardError


def _calls(tag: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    path = runs_dir() / tag / "ledger.jsonl"
    if not path.is_file():
        raise GuardError(f"No session ledger runs/{tag}/ledger.jsonl to replay.")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    opened = next((r for r in rows if r.get("type") == "open"), None)
    if not opened or not opened.get("live"):
        raise GuardError(f"Session {tag} was not a live session: nothing verified to replay.")
    return opened, [r for r in rows if r.get("type") == "tool" and not r.get("planned")]


def _swap(value: Any, old: str, new: str, value_map: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        return value_map[value] if value in value_map else value.replace(old, new)
    if isinstance(value, list):
        return [_swap(v, old, new, value_map) for v in value]
    if isinstance(value, dict):
        return {_swap(k, old, new, value_map): _swap(v, old, new, value_map) for k, v in value.items()}
    return value


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (*_strings(k), *_strings(v))]
    return []


def plan(old_tag: str, new_tag: str, *, value_map: Mapping[str, str] | None = None, skip: set[str] | None = None,
         only: set[str] | None = None) -> list[dict[str, Any]]:
    """[{tool, params, source_invocation, skip: reason|None}] in the earlier session's order."""
    value_map = dict(value_map or {})
    _, rows = _calls(old_tag)
    out = []
    for i, r in enumerate(rows):
        reason = None
        if r.get("status") not in ("ok", "fail"):
            reason = f"{r.get('status')} in {old_tag}"
        elif r.get("status") == "fail" and any(later["tool"] == r["tool"] and later.get("params") == r.get("params")
                                                for later in rows[i + 1:]):
            reason = f"re-run later in {old_tag} with the same parameters"
        elif skip and r["tool"] in skip:
            reason = "skipped (--skip)"
        elif only and r["tool"] not in only:
            reason = "not selected (--only)"
        params = _swap(r.get("params") or {}, old_tag, new_tag, value_map)
        if reason is None:
            named = sorted({s for s in _strings(params) if not RUN_TAG_RE.search(s) and protected_match("any", s)})
            if named:
                reason = f"names cataloged dataset objects ({', '.join(named)}): never used on another tenant"
        out.append({"tool": r["tool"], "params": params, "source_invocation": r.get("invocation"),
                    "source_status": r.get("status"), "skip": reason})
    return out


def run(old_tag: str, session: Any, *, live: bool, env: Mapping[str, str], value_map: Mapping[str, str] | None = None,
        skip: set[str] | None = None, only: set[str] | None = None,
        execute: Callable[..., Any] | None = None, echo: Callable[[str], None] = print) -> list[dict[str, Any]]:
    """Run the replay plan in `session` (its guards decide what is sent). Returns one row per earlier call."""
    from . import runner

    execute = execute or runner.execute
    rows = []
    for step in plan(old_tag, session.tag, value_map=value_map, skip=skip, only=only):
        if step["skip"]:
            rows.append({**step, "status": "skipped"})
            echo(f"  skip  {step['tool']:<32} {step['skip']}")
            continue
        result = execute(step["tool"], dict(step["params"]), session=session, live=live, env=env)
        data = result.as_dict()
        rows.append({**step, "status": result.status, "error": data.get("error"),
                     "checks_failed": [c for c in data.get("checks") or [] if not c.get("ok", True)]})
        echo(f"  {result.status:<5} {step['tool']:<32} (was {step['source_status']} in {old_tag})"
             + (f"  {str(data.get('error'))[:160]}" if data.get("error") else ""))
    return rows
