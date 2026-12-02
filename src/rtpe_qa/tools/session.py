"""Test sessions and their ledger (user decision 2026-11-28, D3).

A session is one test: a run tag (QA<yyyymmddHHMM><4 chars>), a resolved target (realm, account, tenant) and a ledger,
runs/<tag>/ledger.jsonl, that records every call (operation, status, latency, bytes, request/error id), every object
the session created (2xx create, account, tenant, its cleanup tool and its single DELETE) and every delete.

Deletes and updates across tool calls of the same session are allowed only on objects the ledger proves this session
created, with the same account and tenant. Delete targets never come from a list or a search. Closing the session runs
the pending cleanups in reverse creation order (which is reverse dependency order), verifies each object is gone, runs
the read-only leftover check and writes report.json, report.md and metrics.csv.

A dry session (opened without --live) records planned objects so later dry calls can chain on them; a live session
records only what the services answered. Planned objects never count in a live session.
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .. import catalog, openapi, routing
from ..auth import TokenProvider
from ..generic import GenericClient, _body_names, object_params
from ..http import Http
from ..protected import RUN_TAG_RE, DataGuard, ProtectedDataError, new_run_tag
from ..target import GuardError, Target, ec_account, load_service_accounts, resolve_target
from . import tenancy
from .core import now_utc

OPEN, CLOSED = "open", "closed"
RENAMED_KINDS = ("dimension", "lookup_table", "level", "attribute", "pricing_method")  # renames the ledger follows
# (rename_dimension, rename_lookup_table, rename_level, rename_attribute, rename_pricing_method); level and attribute
# renames are scoped to their dimension


def runs_dir() -> Path:
    from ..report import runs_dir as rd

    return rd()


def locks_dir() -> Path:
    return catalog.root() / ".tmp" / "locks"


# ------------------------------------------------------------------------------------------------ ledger

@dataclass
class Ledger:
    records: list[dict[str, Any]]
    live: bool

    @classmethod
    def read(cls, path: Path, live: bool) -> "Ledger":
        records = []
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    records.append(json.loads(line))
        return cls(records, live)

    def _counts(self, rec: dict[str, Any]) -> bool:
        """Planned records count only in a dry session; a live session counts only answered 2xx creates."""
        if rec.get("planned"):
            return not self.live
        status = rec.get("status")
        return isinstance(status, int) and 200 <= status < 300

    def creates(self) -> list[dict[str, Any]]:
        """Objects this session created, under their current names: a rename of a dimension or a lookup table of this
        session (rename_dimension, rename_lookup_table) is followed by the object, its children and their cleanups."""
        found = [r for r in self.records if r.get("type") == "create" and self._counts(r)]
        renames = self.renames()
        return [_follow(r, renames) for r in found] if renames else found

    def renames(self) -> list[dict[str, Any]]:
        """Renames of this session's dimensions and lookup tables, in order (live: after a 2xx; dry: planned)."""
        return [r for r in self.records if r.get("type") == "rename" and r.get("kind") in RENAMED_KINDS
                and (r.get("planned") is True) == (not self.live)]

    def current(self, kind: str, name: str) -> str:
        """The name an object of this session has now (its renames followed). Dimensions and lookup tables only: level
        and attribute names are unique within their dimension, not in the session."""
        for r in self.renames():
            if r["kind"] == kind and r["name"] == name and not r.get("parent"):
                name = r["new"]
        return name

    def deletes(self) -> list[dict[str, Any]]:
        return [r for r in self.records if r.get("type") == "delete" and (r.get("planned") is True) == (not self.live)]

    def known_ids(self) -> list[dict[str, Any]]:
        """Ids read once from objects by their exact names (rtpe_qa.tools.dim_routes): the by-id routes of nodes, whose
        batch create returns no ids. They address an object; ownership still comes from its create record."""
        return [r for r in self.records if r.get("type") == "id" and (r.get("planned") is True) == (not self.live)]

    def _gone(self) -> set[tuple[str, str]]:
        return {(r["kind"], r["name"]) for r in self.deletes() if r.get("gone") or (r.get("planned") and not self.live)}

    @staticmethod
    def _same_owner(rec: dict[str, Any], target: Target | None) -> bool:
        if target is None:
            return True
        sa = target.service_account
        return rec.get("account_id") == sa.id and rec.get("tenant_id") == sa.tenant_id and rec.get("realm") == target.realm

    def find(self, kind: str, name: str, *, target: Target | None = None, include_gone: bool = False) -> dict[str, Any] | None:
        """The latest create of `kind` named `name` (or holding it in `names`) by the same account, tenant and realm."""
        gone = self._gone()
        for rec in reversed(self.creates()):
            if rec.get("kind") != kind or not self._same_owner(rec, target):
                continue
            if rec.get("name") == name or name in (rec.get("names") or []):
                if not include_gone and (kind, name) in gone:
                    return None
                return rec
        return None

    def has_name(self, name: str, *, target: Target | None = None) -> bool:
        """`name` is an object this session created (any kind), or holds objects it created (names, ids)."""
        for rec in self.creates():
            if not self._same_owner(rec, target):
                continue
            if name in (rec.get("name"), rec.get("id")) or name in (rec.get("names") or []):
                return True
        return False

    def owned_ids(self, target: Target | None = None) -> set[str]:
        return {r["id"] for r in self.creates() if r.get("id") and self._same_owner(r, target)}

    def pending(self) -> list[dict[str, Any]]:
        """Objects still to clean up, in reverse creation order (reverse dependency order). Children (nodes, levels,
        records) have no cleanup of their own: their parent's delete removes them. An object whose delete was already
        sent is not pending: a delete is sent once; if it failed, the object follows the approved-cleanup flow."""
        gone = self._gone()
        tried = self._tried()
        return [rec for rec in reversed(self.creates())
                if rec.get("cleanup") and (rec["kind"], rec["name"]) not in gone and (rec["kind"], rec["name"]) not in tried]

    def _tried(self) -> set[tuple[str, str]]:
        return {(r["kind"], r["name"]) for r in self.deletes()}

    def attempted(self, rec: dict[str, Any]) -> bool:
        return (rec["kind"], rec["name"]) in self._tried()

    def failed(self) -> list[dict[str, Any]]:
        """Objects whose delete was sent but which are not (yet) gone: leftovers to report."""
        gone = self._gone()
        tried = self._tried()
        return [r for r in self.creates() if r.get("cleanup") and (r["kind"], r["name"]) in tried and (r["kind"], r["name"]) not in gone]

    def calls(self) -> list[dict[str, Any]]:
        return [r for r in self.records if r.get("type") == "call"]

    def tools(self) -> list[dict[str, Any]]:
        return [r for r in self.records if r.get("type") == "tool"]

    def snapshots(self) -> list[dict[str, Any]]:
        return [r for r in self.records if r.get("type") == "snapshot" and self._counts_snapshot(r)]

    def _counts_snapshot(self, rec: dict[str, Any]) -> bool:
        return (rec.get("planned") is True) == (not self.live)

    def names(self) -> set[str]:
        out: set[str] = set()
        for rec in self.creates():
            out.add(rec["name"])
            out.update(rec.get("names") or [])
        return out


def _follow(rec: dict[str, Any], renames: list[dict[str, Any]]) -> dict[str, Any]:
    """A create record under the current names. Names carry the session's run tag and are unique, so the exact old name
    is replaced wherever the record refers to the renamed object: its own name, its parent and the parameters of the
    cleanup and of the single DELETE that remove it. A level or attribute rename names its dimension (`parent`): it
    applies only to that dimension's object of that name (their names are unique only within the dimension)."""
    rec = copy.deepcopy(rec)
    for r in renames:
        old, new, kind = r["name"], r["new"], r["kind"]
        scope = (r.get("parent") or {}).get("name")
        if scope is not None:
            if rec.get("kind") == kind and rec.get("name") == old and (rec.get("parent") or {}).get("name") == scope:
                rec["name"] = new
            continue
        if rec.get("kind") == kind and rec.get("name") == old:
            rec["name"] = new
        parent = rec.get("parent")
        if isinstance(parent, dict) and parent.get("kind") == kind and parent.get("name") == old:
            parent["name"] = new
        for holder in ((rec.get("cleanup") or {}).get("params"), (rec.get("delete") or {}).get("path")):
            if isinstance(holder, dict):
                for key, value in holder.items():
                    if value == old:
                        holder[key] = new
    return rec


class SessionClient(GenericClient):
    """GenericClient of a session. On top of the run-tag rules of the base client (new objects carry the session's
    tag, datasets are never touched, nothing bulk), every write addressed to an existing object (its path anchor, or
    the names a batch delete lists) needs the ledger's proof that this session created it with the same account and
    tenant (D3, user decision 2026-11-28). The ledger is re-read on every check, so objects of earlier tool calls of the
    session count; objects of this invocation count through `pending_names` (dry runs included).
    It also implements D2: the tenant-wide operations of catalog/generic-client.yaml ec_tenant_wide, only for an EC
    account in qa2 and only after a snapshot of the setting."""

    def __init__(self, *args: Any, session: "Session", **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.session = session
        self.pending_names: set[str] = set()
        self.snapshots: set[str] = set()

    def _tenant_wide_allowed(self, op: openapi.Operation) -> str | None:
        return tenancy.tenant_wide_allowed(op.key, self.target, self.session, self.snapshots)

    def owns_existing(self, value: str) -> bool:
        return (value in self.owned_ids or value in self.pending_names
                or self.session.ledger().has_name(value, target=self.target))

    def _check_ownership(self, op: openapi.Operation, path: Mapping[str, str], body: Any, probe: bool = False) -> None:
        super()._check_ownership(op, path, body, probe)
        objects = object_params(op)
        if objects:
            anchor = str(path[objects[0]])
            if not self.owns_existing(anchor):
                raise ProtectedDataError(
                    f"{op.key} refused: {anchor!r} is not in the ledger of session {self.session.tag}. Only objects this "
                    "session created (2xx create, same account and tenant) can be changed, extended or deleted "
                    f"({tenancy.DECISION}, D3); targets never come from a list or a search.")
            return
        if op.method == "DELETE" or "delete" in op.operation_id.lower():
            for name in _body_names(body):
                if not self.owns_existing(name):
                    raise ProtectedDataError(f"{op.key} refused: {name!r} is not in the ledger of session {self.session.tag}.")


# ------------------------------------------------------------------------------------------------ session

@dataclass
class Session:
    tag: str
    meta: dict[str, Any]

    # ---------------------------------------------------------------- paths and state
    @property
    def folder(self) -> Path:
        return runs_dir() / self.tag

    @property
    def ledger_path(self) -> Path:
        return self.folder / "ledger.jsonl"

    @property
    def live(self) -> bool:
        return bool(self.meta.get("live"))

    @property
    def closed(self) -> bool:
        return self.meta.get("state") == CLOSED

    def where(self) -> dict[str, Any]:
        m = self.meta
        return {"realm": m["realm"], "alias": m.get("alias"), "cloud": m["cloud"], "namespace": m["namespace"],
                "account": m["account"], "account_id": m["account_id"], "tenant_id": m["tenant_id"],
                "environment_id": m["environment_id"], "suite": m["suite"]}

    def ledger(self) -> Ledger:
        return Ledger.read(self.ledger_path, self.live)

    def append(self, record: dict[str, Any]) -> None:
        """Append one record. Planned records of a live session (a dry run of a tool) are not written: the ledger of a
        live session holds only what the services answered."""
        if self.live and record.get("planned"):
            return
        if self.live and record.get("type") == "call" and record.get("status") is None and not record.get("note"):
            return
        self.folder.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, default=str) + "\n")

    def save(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / "session.json").write_text(json.dumps(self.meta, indent=2), encoding="utf-8")

    # ---------------------------------------------------------------- open / load
    @classmethod
    def open(cls, realm: str, *, service_account: str | None = None, namespace: str = "PODPPS", live: bool = False,
             approval: str | None = None, purpose: str = "", cloud: str | None = None,
             env: Mapping[str, str] | None = None, tag: str | None = None) -> "Session":
        env = os.environ if env is None else env
        suite = session_suite(service_account)
        target = resolve_target(realm, suite=suite, namespace=namespace, service_account=service_account, cloud=cloud, env=env)
        if target.tier != "safe":
            raise GuardError(f"Sessions run only in qa1 and qa2 (safe realms); {target.realm} is {target.tier} (out of scope).")
        account = target.service_account
        granted = tenancy.check_session_open(account.name, target.realm, approval)
        tag = tag or new_run_tag()
        if not RUN_TAG_RE.fullmatch(tag):
            raise GuardError(f"Invalid run tag {tag!r}.")
        meta = {
            "tag": tag, "state": OPEN, "live": bool(live), "opened_utc": now_utc(), "purpose": purpose,
            "realm": target.realm, "alias": target.alias, "cloud": target.cloud, "namespace": target.namespace,
            "suite": target.suite, "account": account.name, "account_id": account.id, "tenant_id": account.tenant_id,
            "environment_id": account.environment_id, "approval": granted["id"] if granted else None,
            "policy": tenancy.account_policy(account.name).ask_before,
            # the cluster that serves the session's entrance from where it runs (catalog/serving.yaml, rtpe-qa route-check)
            "serving": routing.serving(target.realm, target.namespace, env=env, tenant=account.tenant_id,
                                       environment=account.environment_id).as_dict(),
        }
        session = cls(tag, meta)
        if session.folder.exists() and (session.folder / "session.json").exists():
            raise GuardError(f"Session {tag} already exists.")
        if live and ec_account(account.name):
            take_lock(account.name, tag)
        session.save()
        if live and granted:
            tenancy.consume(granted, tag)  # a one-time approval is used up by this live session
        session.append({"type": "open", "when": meta["opened_utc"], **{k: meta[k] for k in (
            "tag", "live", "realm", "cloud", "namespace", "suite", "account", "account_id", "tenant_id", "environment_id",
            "approval", "purpose")}})
        return session

    @classmethod
    def load(cls, tag: str) -> "Session":
        if not RUN_TAG_RE.fullmatch(tag or ""):
            raise GuardError(f"Invalid session tag {tag!r}: expected QA<yyyymmddHHMM><4 chars>.")
        path = runs_dir() / tag / "session.json"
        if not path.is_file():
            raise GuardError(f"No session {tag} (runs/{tag}/session.json). Open one with `rtpe-qa session open`.")
        return cls(tag, json.loads(path.read_text(encoding="utf-8")))

    # ---------------------------------------------------------------- target and client
    def target(self, env: Mapping[str, str] | None = None) -> Target:
        env = os.environ if env is None else env
        m = self.meta
        target = resolve_target(m["realm"], suite=m["suite"], namespace=m["namespace"], service_account=m["account"],
                                cloud=m["cloud"], env=env)
        sa = target.service_account
        if (sa.id, sa.tenant_id, sa.environment_id) != (m["account_id"], m["tenant_id"], m["environment_id"]):
            raise GuardError(f"Session {self.tag}: the account resolves differently now ({sa.id}, {sa.tenant_id}, "
                             f"{sa.environment_id}); the session's objects belong to {m['account_id']} / {m['tenant_id']}.")
        return target

    def client(self, *, live: bool, env: Mapping[str, str] | None = None, http: Http | None = None) -> "SessionClient":
        env = os.environ if env is None else env
        if live and not self.live:
            raise GuardError(f"Session {self.tag} is a dry session: open a live session (`rtpe-qa session open --live`) to send.")
        if self.closed and live:
            raise GuardError(f"Session {self.tag} is closed.")
        target = self.target(env)
        from ..localsettings import for_realm

        env = for_realm(env, target.realm)
        http = http or Http(dry_run=not live)
        tokens = TokenProvider(target, http, dry_run=not live, env=env)
        client = SessionClient(target, http, tokens, guard=DataGuard(self.tag), session=self)
        client.owned_ids |= self.ledger().owned_ids(target)
        return client

    # ---------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        ledger = self.ledger()
        from .core import summarize_calls

        tools = ledger.tools()
        return {
            "session": self.tag, "state": self.meta.get("state"), "live": self.live, "where": self.where(),
            "approval": self.meta.get("approval"), "policy": self.meta.get("policy"),
            "objects": [{k: r.get(k) for k in ("kind", "name", "id", "tool") if r.get(k) is not None}
                        | ({"count": len(r["names"])} if r.get("names") else {}) for r in ledger.creates()],
            "pending_cleanups": [{"kind": r["kind"], "name": r["name"], "cleanup": r["cleanup"]} for r in ledger.pending()],
            "tools": [{"tool": t["tool"], "status": t["status"], "duration_ms": t.get("duration_ms")} for t in tools],
            "metrics": summarize_calls(ledger.calls()),
        }


def session_suite(service_account: str | None) -> str:
    """Target suite of a session: the EC pool resolves to 'heavy' (tenant-wide and disruptive tools); other accounts to
    the first write-capable purpose they declare (e2e, functional, smoke, customer_like)."""
    if ec_account(service_account):
        return "heavy"
    name = service_account or catalog.load("service-accounts")["selection"]["default_in_safe_realms"]
    account = next((a for a in load_service_accounts().values() if name in (a.name, a.id)), None)
    if account is None:
        raise GuardError(f"Unknown service account {name!r} (catalog/service-accounts.yaml).")
    for suite, purpose in (("e2e", "e2e"), ("functional", "functional"), ("smoke", "smoke"), ("customer_like", "customer_like")):
        if purpose in account.purpose:
            return suite
    raise GuardError(f"Service account {account.name} declares no purpose a session can use ({', '.join(account.purpose)}).")


# ------------------------------------------------------------------------------------------------ EC lock

def take_lock(account: str, tag: str) -> None:
    """One EC account per concurrent run (catalog/service-accounts.yaml ec_pool.rule)."""
    folder = locks_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{account}.lock"
    if path.exists():
        holder = path.read_text(encoding="utf-8").strip()
        try:
            other = Session.load(holder)
            busy = not other.closed
        except GuardError:
            busy = False
        if busy and holder != tag:
            raise GuardError(f"{account} is in use by open session {holder} (one EC account per concurrent run). Close it "
                             "or use another EC account (rtpe-ec, rtpe-ec2, rtpe-ec3).")
    path.write_text(tag, encoding="utf-8")


def release_lock(account: str, tag: str) -> None:
    path = locks_dir() / f"{account}.lock"
    if path.exists() and path.read_text(encoding="utf-8").strip() == tag:
        path.unlink()


def list_sessions(state: str | None = None) -> list[dict[str, Any]]:
    out = []
    root = runs_dir()
    for path in sorted(root.glob("*/session.json")) if root.is_dir() else []:
        meta = json.loads(path.read_text(encoding="utf-8"))
        if state and meta.get("state") != state:
            continue
        out.append({k: meta.get(k) for k in ("tag", "state", "live", "realm", "account", "opened_utc", "closed_utc", "purpose")})
    return out
