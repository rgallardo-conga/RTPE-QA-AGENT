"""Read-only leftover checks: which objects carrying a run tag exist in the tenant (catalog/leftovers.yaml).

Used after every run that writes (recipes, security probes) to prove that nothing of the run is left, and to report
objects of earlier runs. This module only plans and sends GETs: it has no way to delete anything. Objects found are
reported and left in place (user decision 2026-11-27: the agent deletes only what it creates in the same run).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import httpx
import yaml

from . import catalog
from .generic import GenericClient, PlannedCall
from .protected import RUN_TAG_RE

_VAR = re.compile(r"\$\{([^}]+)\}")


@dataclass
class Check:
    call: str
    url: str
    status: int | None = None
    found: list[str] = field(default_factory=list)  # strings carrying the tag (names, codes, ids)
    note: str = ""

    @property
    def verdict(self) -> str:
        if self.found:
            return "found"
        if self.status is None:
            return "planned" if not self.note else "error"
        if self.note.startswith("KNOWN"):
            return "known"
        return "absent" if self.status in (200, 204, 404) else "unknown"


def config() -> dict[str, Any]:
    return catalog.load("leftovers")


def accepted(tag: str | None, found: Any, *, account: str, realm: str) -> dict[str, str]:
    """name -> why, for found objects that are accepted permanent leftovers (catalog/leftovers.yaml permanent): listed
    by exact name with accepted: true, or left by design by a run of `tag` that recorded the object's 2xx create itself
    (its live recipe report or its tool session ledger, same account and realm: a rule, under a user decision).
    Everything else found stays a leftover."""
    perm = config().get("permanent") or {}
    found = set(found or ())
    out: dict[str, str] = {}
    for entry in perm.get("objects") or []:
        if entry.get("accepted") and entry.get("object") in found:
            out[entry["object"]] = f"accepted permanent leftover: {entry.get('decision') or entry.get('why')}"
    for rule in perm.get("rules") or [] if tag else []:
        name = str(rule["object"]).replace("${tag}", tag)
        if name in found and name not in out and realm in ((rule.get("accounts") or {}).get(account) or []) \
                and _run_created(tag, rule, account, realm, name):
            out[name] = f"accepted permanent leftover (rule {rule['id']}): {rule['decision']}"
    return out


def _run_created(tag: str, rule: dict[str, Any], account: str, realm: str, name: str) -> bool:
    """The run recorded a 2xx create of the object (same account and realm): the live report of the rule's recipe for
    this run tag, or the run's tool session ledger (a live create of exactly `name` by the rule's create call)."""
    import json

    from .report import runs_dir

    path = runs_dir() / tag / f"recipe-{rule.get('recipe')}.json"
    if rule.get("recipe") and path.is_file():
        rep = json.loads(path.read_text(encoding="utf-8"))
        if rep.get("live") and (rep.get("who") or {}).get("service_account") == account \
                and (rep.get("where") or {}).get("realm") == realm \
                and any(isinstance(r, dict) and r.get("call") == rule["create_call"] and r.get("ok") for r in rep.get("data") or []):
            return True
    ledger = runs_dir() / tag / "ledger.jsonl"
    if not ledger.is_file():
        return False
    for line in ledger.read_text(encoding="utf-8").splitlines():
        rec = json.loads(line) if line.strip() else {}
        status = rec.get("status")
        if rec.get("type") == "create" and rec.get("op") == rule["create_call"] and rec.get("name") == name \
                and rec.get("planned") is False and isinstance(status, int) and 200 <= status < 300 \
                and rec.get("account") == account and rec.get("realm") == realm:
            return True
    return False


def candidate_names(tag: str) -> dict[str, set[str]]:
    """operation key of a by_name check -> names the recipes (and the security probes) give such objects, for `tag`,
    plus the names a tool session ledger of that tag recorded (runs/<tag>/ledger.jsonl, by object kind)."""
    sources: dict[str, dict[str, str]] = {}
    for entry in config()["by_name"]:
        for op, where in (entry.get("from") or {}).items():
            sources.setdefault(op, {})[entry["call"]] = where
    out: dict[str, set[str]] = {entry["call"]: {f"{tag}_SEC"} for entry in config()["by_name"]}
    for path in sorted((catalog.root() / "recipes").glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        variables = {k: str(v) for k, v in (data.get("vars") or {}).items()}
        for step in _steps(data.get("steps") or []):
            for check, where in sources.get(step.get("call", ""), {}).items():
                value = _pick(step, where)
                name = _render(value, tag, variables) if isinstance(value, str) else None
                if name:
                    out[check].add(name)
    for check, names in ledger_names(tag).items():
        out.setdefault(check, set()).update(names)
    return out


def ledger_names(tag: str) -> dict[str, set[str]]:
    """by_name check -> names of objects a tool session of `tag` created (live creates, deleted or not: the check
    proves they are gone). Read-only: the ledger only says which names to read."""
    import json

    from .report import runs_dir

    path = runs_dir() / tag / "ledger.jsonl"
    if not path.is_file():
        return {}
    by_kind: dict[str, str] = {}
    for entry in config()["by_name"]:
        for kind in entry.get("kinds") or []:
            by_kind[kind] = entry["call"]
    out: dict[str, set[str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("type") not in ("create", "rename") or rec.get("planned"):
            continue
        check = by_kind.get(rec.get("kind", ""))
        name = rec.get("new") if rec["type"] == "rename" else rec.get("name")  # a renamed object is read under both names
        if check and tag in str(name or ""):
            out.setdefault(check, set()).add(name)
    return out


def _steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for step in steps:
        out.append(step)
        if isinstance(step.get("cleanup"), dict):
            out.append(step["cleanup"])
    return out


def _pick(step: dict[str, Any], where: str) -> Any:
    """`body`, or a dotted path into the step: path.name, body.name, body.baseUom.uomCode."""
    if where == "body":
        return step.get("body")
    root, *keys = where.split(".")
    holder: Any = step.get(root)
    for key in keys:
        if not isinstance(holder, dict):
            return None
        holder = holder.get(key)
    return holder


def _render(value: str, tag: str, variables: dict[str, str], depth: int = 0) -> str | None:
    def sub(m: re.Match[str]) -> str:
        name = m.group(1)
        if name == "tag":
            return tag
        if name in variables and depth < 5:
            return _render(variables[name], tag, variables, depth + 1) or m.group(0)
        return m.group(0)

    text = _VAR.sub(sub, value)
    return text if tag in text and "${" not in text else None


def _matcher(tag: str | None):
    if tag:
        return lambda s: tag in s
    return lambda s: bool(RUN_TAG_RE.search(s))


def _strings(data: Any) -> list[str]:
    if isinstance(data, str):
        return [data]
    if isinstance(data, list):
        return [s for v in data for s in _strings(v)]
    if isinstance(data, dict):
        return [s for v in data.values() for s in _strings(v)]
    return []


def _field_strings(data: Any, keys: set[str]) -> list[str]:
    """Strings under the given keys only (a list entry's own identifier, not the ids it references)."""
    if isinstance(data, list):
        return [s for v in data for s in _field_strings(v, keys)]
    if isinstance(data, dict):
        out: list[str] = []
        for key, value in data.items():
            if key in keys:
                out += _strings(value)
            elif isinstance(value, (list, dict)):
                out += _field_strings(value, keys)
        return out
    return []


def plan(client: GenericClient, tag: str | None, services: list[str] | None = None) -> list[tuple[PlannedCall, str]]:
    """[(planned GET, kind)] kind = list | name. tag None = any run tag (lists only: names need a tag). Services the
    account may not call here (account gap, catalog/service-accounts.yaml) are skipped: they cannot hold its objects."""
    out: list[tuple[PlannedCall, str]] = []
    sa = client.target.service_account

    def selected(service: str) -> bool:
        return (not services or service in services) and not sa.denied_reason(service)

    for entry in config()["lists"]:
        service, _, op_id = entry["call"].partition(".")
        if not selected(service):
            continue
        out.append((client.plan(service, op_id), "list"))
    if tag:
        names = candidate_names(tag)
        for entry in config()["by_name"]:
            service, _, op_id = entry["call"].partition(".")
            if not selected(service):
                continue
            for name in sorted(names[entry["call"]]):
                out.append((client.plan(service, op_id, path={entry["param"]: name}, headers=entry.get("headers")), "name"))
    for planned, _ in out:
        if planned.kind != "read":
            raise AssertionError(f"leftover checks only read: {planned.operation.key}")
    return out


def run(client: GenericClient, tag: str | None, services: list[str] | None = None) -> list[Check]:
    match = _matcher(tag)
    known = {e["call"]: e.get("known") for e in config()["lists"]}
    fields = {e["call"]: set(e["fields"]) for e in config()["lists"] if e.get("fields")}
    checks = []
    for planned, kind in plan(client, tag, services):
        key = planned.operation.key
        check = Check(key, planned.url)
        try:
            res = client.call(planned, max_chars=200)
        except httpx.HTTPError as exc:
            check.note = type(exc).__name__
            checks.append(check)
            continue
        check.status = res.status
        if kind == "list":
            if 200 <= res.status < 300:
                strings = _field_strings(res.data, fields[key]) if key in fields else _strings(res.data)
                check.found = sorted({s for s in strings if match(s)})
            elif known.get(key) and res.status >= 500:
                check.note = f"KNOWN ({known[key]})"
        elif 200 <= res.status < 300 and res.data not in (None, "", [], {}):
            check.found = [planned.url.rsplit("/", 1)[-1]]
        checks.append(check)
    return checks


def summarize(checks: list[Check], tag: str | None, accepted_: dict[str, str] | None = None) -> str:
    what = f"run tag {tag}" if tag else "any run tag"
    lines = [f"Leftover check ({what}): read-only, nothing is deleted."]
    for c in checks:
        mark = {"found": "FOUND", "absent": "none", "known": "KNOWN", "unknown": "?", "error": "ERR", "planned": "plan"}[c.verdict]
        status = c.status if c.status is not None else "-"
        detail = ", ".join(c.found[:12]) + (f" (+{len(c.found) - 12})" if len(c.found) > 12 else "") if c.found else c.note
        lines.append(f"  {mark:<6}{status!s:>4}  {c.call:<36} {detail}")
    accepted_ = accepted_ or {}
    found = sorted({s for c in checks for s in c.found} - set(accepted_))
    unsure = [c for c in checks if c.verdict in ("unknown", "error")]
    if accepted_:
        lines.append("")
        lines += [f"  ACCEPTED {name}: {why}" for name, why in sorted(accepted_.items())]
    if found:
        lines.append(f"\n{len(found)} objects carry the tag. They are left in place: deleting them needs the user's approval of "
                     "that specific cleanup.")
    else:
        lines.append(("\nNo other object carries the tag: the accepted permanent leftovers above are not a failure."
                      if accepted_ else "\nNo object carries the tag.")
                     + (f" {len(unsure)} checks were inconclusive." if unsure else ""))
    return "\n".join(lines)
