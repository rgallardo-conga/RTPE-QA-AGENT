"""Tenant policy (user decisions 2026-11-28): which account the agent may use without asking, which ones need a fresh
approval, the approvals the user gave (catalog/approvals.yaml) and the tenant-wide exception of the EC tenants (D2).

catalog/service-accounts.yaml service_accounts.<name>.policy:
  ask_before    never           any test (EC tenants, qa2): heavy, destructive, indexing, cross-env confirmation
                load_over_5min  smoke and small tests without asking; load longer than 5 min or high load needs approval
                always          every use needs the user's approval for that use (an approval id of catalog/approvals.yaml)
  long_limit_s  live load-type runs planned longer than this need an explicit request for a long test (--allow-long)

Approvals (catalog/approvals.yaml) name the accounts and realms they cover, the tools they allow (sessions) and the CLI
commands they allow (`commands`). Restricted tools (e.g. creating currencies, user decision 2026-11-27) run only where an
approval lifts the restriction.

Every live use of an account goes through check_live_use (called by rtpe_qa.auth.authorize, the gate in front of every
token request and of the key handed to an external runner): an `always` account is refused unless the approval in effect
(`--approval <id>` of the CLI command, or the session's) covers the account, the realm and what runs.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

import yaml

from .. import catalog
from ..target import GuardError, Target, ec_account, needs_approval

if TYPE_CHECKING:
    from .session import Session

ASK = ("never", "load_over_5min", "always")
# tools every session may use (reads of its own state; leftovers and whoami only read)
SESSION_TOOLS = frozenset({"session_open", "session_status", "session_close", "plan_prerequisites", "leftovers", "whoami"})
DECISION = "user decision 2026-11-28"


class PolicyError(GuardError):
    """The tenant policy refuses this use of the account."""


def _accounts() -> dict[str, Any]:
    return catalog.load("service-accounts")["service_accounts"]


def account_name(name_or_id: str) -> str:
    for name, raw in _accounts().items():
        if name_or_id in (name, raw.get("id")):
            return name
    raise PolicyError(f"Unknown service account {name_or_id!r} (catalog/service-accounts.yaml).")


class AccountPolicy(dict):
    @property
    def ask_before(self) -> str:
        return self["ask_before"]

    @property
    def long_limit_s(self) -> int:
        return int(self.get("long_limit_s") or 600)


def account_policy(name_or_id: str) -> AccountPolicy:
    name = account_name(name_or_id)
    raw = dict(_accounts()[name].get("policy") or {})
    ask = raw.get("ask_before", "always")
    if ask not in ASK:
        raise PolicyError(f"{name}: policy.ask_before {ask!r} is not one of {', '.join(ASK)}.")
    return AccountPolicy({"account": name, "ask_before": ask, "long_limit_s": raw.get("long_limit_s", 600),
                          "uses": raw.get("uses") or [], "notes": raw.get("notes", "")})


def long_limit_s(name_or_id: str | None) -> int:
    """Seconds a live load-type run of this account may last without an explicit request for a long test."""
    if not name_or_id:
        return 600
    try:
        return account_policy(name_or_id).long_limit_s
    except PolicyError:
        return 600


@lru_cache(maxsize=None)
def _approvals_raw() -> dict[str, Any]:
    return catalog.load("approvals") or {}


def approvals() -> dict[str, dict[str, Any]]:
    return {a["id"]: a for a in _approvals_raw().get("approvals") or []}


def restricted_tools() -> dict[str, dict[str, Any]]:
    """Restricted tools (catalog/approvals.yaml): {tool: {reason, standing: {by, accounts: {account: [realms]}},
    never: {account: why}}}. A plain string in the catalog is the reason alone."""
    out: dict[str, dict[str, Any]] = {}
    for tool, raw in (_approvals_raw().get("restricted_tools") or {}).items():
        rule = raw if isinstance(raw, dict) else {"reason": raw}
        out[tool] = {"reason": " ".join(str(rule.get("reason") or "").split()), "standing": dict(rule.get("standing") or {}),
                     "never": {a: " ".join(str(w).split()) for a, w in (rule.get("never") or {}).items()}}
    return out


def unusable(approval: dict[str, Any], consumer: str | None = None) -> str | None:
    """Why an approval covers nothing now, or None: closed (kept as history), or one-time and used up by another run
    (the session or run that consumed it, `consumer`, keeps it)."""
    if approval.get("closed"):
        return (f"Approval {approval['id']} is closed ({approval['closed']}: "
                f"{' '.join(str(approval.get('closed_why') or '').split())}); it is kept as history and covers nothing")
    used = consumed_by(approval) if approval.get("once") or approval.get("consumed_by") else None
    if used and used != consumer:
        return f"Approval {approval['id']} was one-time and session {used} consumed it"
    return None


def covers(approval: dict[str, Any], account: str, realm: str) -> bool:
    return realm in ((approval.get("accounts") or {}).get(account) or [])


def consumed_path() -> Path:
    return catalog.root() / "catalog" / "approvals-consumed.yaml"


def consumed_by(approval: dict[str, Any]) -> str | None:
    """The session that consumed a one-time approval (catalog/approvals.yaml consumed_by, or the generated
    catalog/approvals-consumed.yaml), or None."""
    if approval.get("consumed_by"):
        return str(approval["consumed_by"])
    path = consumed_path()
    if path.is_file():
        used = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        entry = (used.get("consumed") or {}).get(approval["id"])
        if entry:
            return str(entry.get("session"))
    return None


def consume(approval: dict[str, Any], session_tag: str) -> None:
    """Record that a live session used a one-time approval: it is refused from now on."""
    if not approval.get("once"):
        return
    path = consumed_path()
    used = (yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None) or {}
    used.setdefault("consumed", {})[approval["id"]] = {"session": session_tag, "when_utc": _now()}
    header = ("# GENERATED by rtpe_qa.tools.tenancy: one-time approvals of catalog/approvals.yaml and the live session that\n"
              "# consumed each. A consumed approval is refused. Do not edit by hand.\n")
    path.write_text(header + yaml.safe_dump(used, sort_keys=True), encoding="utf-8", newline="\n")


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def approval_for(approval_id: str, account: str, realm: str, consumer: str | None = None) -> dict[str, Any]:
    """The approval, if it exists, covers the account in the realm and was not used up by another run. consumer: the
    session (or CLI run) in progress: a one-time approval it consumed itself still covers it."""
    found = approvals().get(approval_id)
    if found is None:
        raise PolicyError(f"No approval {approval_id!r} in catalog/approvals.yaml. Ask the user first, then record the "
                          "approval there (who, when, accounts, realms, tools or commands).")
    why = unusable(found, consumer)
    if why:
        raise PolicyError(f"{why}: ask the user again before any further use of {account}.")
    if not covers(found, account, realm):
        raise PolicyError(f"Approval {approval_id} does not cover {account} in {realm} "
                          f"(it covers: {', '.join(f'{a} {r}' for a, r in (found.get('accounts') or {}).items())}).")
    return found


def check_session_open(account: str, realm: str, approval_id: str | None) -> dict[str, Any] | None:
    """Raise unless a session of `account` in `realm` may open; returns the approval it uses (or None)."""
    policy = account_policy(account)
    if policy.ask_before == "always":
        if not approval_id:
            raise PolicyError(
                f"{account} needs the user's approval before every use ({DECISION}): ask the user, record the approval "
                f"in catalog/approvals.yaml and open the session with --approval <id>.")
        return approval_for(approval_id, account, realm)
    if approval_id:
        return approval_for(approval_id, account, realm)
    return None


def approval_tools(approval: dict[str, Any], account: str) -> list[str] | str:
    """The tools an approval allows for this account (tools_by_account narrows the general list)."""
    narrowed = (approval.get("tools_by_account") or {}).get(account)
    return narrowed if narrowed is not None else (approval.get("tools") or [])


def check_tool(tool: str, side_effect: str, ec_only: bool, target: Target, approval_id: str | None,
               consumer: str | None = None) -> None:
    """Raise unless the session's account may run `tool` here. consumer: the session's tag (a one-time approval it
    consumed itself still covers it); a closed approval, or one used up by another run, covers nothing and lifts no
    restriction."""
    account = target.service_account.name
    if side_effect == "forbidden":
        raise PolicyError(f"{tool} is forbidden: never sent.")
    if (ec_only or side_effect == "tenant-wide") and not (ec_account(account) and target.realm == "staging"):
        raise PolicyError(f"{tool} is tenant-wide or disruptive: only the EC accounts (rtpe-ec, rtpe-ec2, rtpe-ec3) in qa2 "
                          f"may run it ({DECISION}, D2); this session uses {account} in {target.realm}.")
    approval = approval_for(approval_id, account, target.realm, consumer=consumer) if approval_id else None
    if approval is not None and tool not in SESSION_TOOLS:
        allowed = approval_tools(approval, account)
        if allowed != "any" and tool not in allowed:
            raise PolicyError(f"{tool} is not covered by approval {approval_id} for {account} (it allows: "
                              f"{', '.join(allowed)}). Ask the user before any other use of this account.")
    rule = restricted_tools().get(tool)
    if rule:
        never = rule["never"].get(account)
        if never:
            raise PolicyError(f"{tool} is restricted ({rule['reason']}) and never runs with {account}, whatever an approval "
                              f"says: {never}.")
        standing = rule["standing"].get("accounts") or {}
        if target.realm in (standing.get(account) or []):
            return  # the standing rule lifts it here (catalog/approvals.yaml restricted_tools.<tool>.standing)
        lifted = [a["id"] for a in approvals().values() if tool in approval_tools(a, account)
                  and covers(a, account, target.realm) and unusable(a, consumer) is None]
        if not lifted:
            where = ", ".join(f"{a} ({', '.join(r)})" for a, r in standing.items())
            raise PolicyError(f"{tool} is restricted ({rule['reason']}); "
                              + (f"the standing rule lifts it only for {where}, and " if where else "")
                              + f"no open approval of catalog/approvals.yaml lifts it for {account} in {target.realm}.")


def ec_tenant_wide() -> dict[str, str]:
    return dict(catalog.load("generic-client").get("ec_tenant_wide") or {})


# ------------------------------------------------------------------------------------------------ live use (every path)

# read-only checks of the account's own state: any approval that covers the account and realm covers them (as the
# SESSION_TOOLS do in a session)
CLI_IMPLICIT = frozenset({"leftovers", "whoami"})


@dataclass
class Grant:
    """What runs now and the approval given for it. use: a CLI command as approvals name it ('sweep',
    'recipe:companyp-smoke', 'security:operations', 'load:lookup') or a session tool ('tool:whoami'). approval: the
    `--approval <id>` of the command, or the session's. consumer: the run that consumes a one-time approval (the session
    tag, or the CLI run's tag; set at the first live use when nothing named it)."""

    use: str
    approval: str | None = None
    consumer: str | None = None


_GRANT: ContextVar[Grant | None] = ContextVar("rtpe_qa_live_grant", default=None)


@contextmanager
def live_use(use: str, approval: str | None = None, consumer: str | None = None) -> Iterator[Grant]:
    """The grant in effect for what runs inside (the CLI command, or one tool call of a session)."""
    grant = Grant(use, approval or None, consumer)
    token = _GRANT.set(grant)
    try:
        yield grant
    finally:
        _GRANT.reset(token)


def current_grant() -> Grant | None:
    return _GRANT.get()


def note_run(tag: str | None) -> None:
    """The run tag of the CLI run in progress: it consumes a one-time approval (kept when a run already named itself)."""
    grant = _GRANT.get()
    if grant is not None and tag and grant.consumer is None:
        grant.consumer = tag


def asks_always(name_or_id: str | None) -> bool:
    """The account needs the user's approval before every use (policy ask_before: always; an account the catalog does
    not list counts as one)."""
    return needs_approval(name_or_id)


def approval_commands(approval: dict[str, Any], account: str) -> list[str] | str:
    """The CLI commands an approval allows for this account (`commands`, narrowed by `commands_by_account`)."""
    narrowed = (approval.get("commands_by_account") or {}).get(account)
    return narrowed if narrowed is not None else (approval.get("commands") or [])


def covers_use(approval: dict[str, Any], account: str, use: str) -> bool:
    """A tool use ('tool:<name>') needs the tool in the approval's tools (the session tools always pass); a command
    needs an entry equal to it or naming its command ('recipe' covers 'recipe:companyp-smoke'); leftovers and whoami
    pass with any approval of the account and realm."""
    if use.startswith("tool:"):
        tool = use[len("tool:"):]
        allowed = approval_tools(approval, account)
        return tool in SESSION_TOOLS or allowed == "any" or tool in allowed
    if use.split(":", 1)[0] in CLI_IMPLICIT:
        return True
    allowed = approval_commands(approval, account)
    return allowed == "any" or any(use == c or use.startswith(f"{c}:") for c in allowed)


def _allowed_text(approval: dict[str, Any], account: str) -> str:
    commands = approval_commands(approval, account)
    tools = approval_tools(approval, account)
    parts = [f"commands {commands if commands == 'any' else ', '.join(commands)}" if commands else "",
             f"session tools {tools if tools == 'any' else ', '.join(tools)}" if tools else ""]
    return "; ".join(p for p in parts if p) or "nothing"


def check_live_use(account: str, realm: str, grant: Grant | None, *, consume_once: bool = True) -> dict[str, Any] | None:
    """The user's rule for a live use of an account (user decision 2026-11-28; coordinator 2026-12-02: on every live
    path, not only sessions): an account whose policy is `ask_before: always` (company-p, global-platform-qe,
    smoke-test) is refused unless the approval in effect covers the account, the realm and what runs, and a one-time
    approval was not used up by another run. The first live use consumes a one-time approval (consume_once; never in a
    dry run or a rehearsal). Returns the approval used; None for an account that needs none."""
    if not asks_always(account):
        return None
    use = grant.use if grant else "this run"
    if grant is None or not grant.approval:
        raise PolicyError(f"{account} needs the user's approval before every use ({DECISION}): nothing is sent for {use} "
                          f"in {realm} without --approval <id> of catalog/approvals.yaml that covers {account}, {realm} and "
                          f"{use}. Ask the user first, then record the approval there (who, when, what).")
    approval = approval_for(grant.approval, account, realm, consumer=grant.consumer)
    if not covers_use(approval, account, use):
        raise PolicyError(f"Approval {approval['id']} does not cover {use} for {account} (it allows: "
                          f"{_allowed_text(approval, account)}). Ask the user before any other use of this account.")
    if consume_once and approval.get("once") and consumed_by(approval) is None:
        grant.consumer = grant.consumer or f"rtpe-qa {use} at {_now()}"
        consume(approval, grant.consumer)
    return approval


def approval_problem(account: str, realm: str, grant: Grant | None = None) -> str | None:
    """Why a live use of the account would be refused now (nothing consumed), or None."""
    try:
        check_live_use(account, realm, current_grant() if grant is None else grant, consume_once=False)
    except PolicyError as exc:
        return str(exc)
    return None


def approval_notice(account: str, realm: str, use: str | None = None) -> str | None:
    """What a dry run prints about the approval rule for this account (Target.describe); None for an account that needs
    no approval. use: what will run, when it differs from the grant in effect (a planned command)."""
    if not asks_always(account):
        return None
    grant = current_grant()
    if use is not None:
        grant = Grant(use, grant.approval if grant else None, grant.consumer if grant else None)
    problem = approval_problem(account, realm, grant)
    if problem:
        return f"NEEDED, a live run is refused: {problem}"
    approval = approvals()[grant.approval]  # type: ignore[union-attr]
    return (f"{approval['id']} covers {account} in {realm} for {grant.use}"  # type: ignore[union-attr]
            + ("; one-time: the live run uses it up" if approval.get("once") else ""))


def tenant_wide_allowed(op_key: str, target: Target, session: "Session | None", snapshots: set[str]) -> str | None:
    """Why a tenant-wide or cache operation may be sent by this session, or None (D2: EC accounts in qa2 only, with a
    snapshot of the setting first; the restore is the session's cleanup)."""
    setting = ec_tenant_wide().get(op_key)
    if setting is None or session is None:
        return None
    if not (ec_account(target.service_account.name) and target.realm == "staging" and target.suite == "heavy"):
        return None
    if setting != "cache":
        taken = snapshots | {s.get("what") for s in session.ledger().snapshots()}
        if setting not in taken:
            return None
    return (f"tenant-wide {setting} on {target.service_account.name} (qa2): allowed by {DECISION} (D2)"
            + ("" if setting == "cache" else "; snapshot taken, restore registered as the session's cleanup"))
