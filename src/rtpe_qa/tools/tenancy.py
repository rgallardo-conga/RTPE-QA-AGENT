"""Tenant policy (user decisions 2026-11-28): which account the agent may use without asking, which ones need a fresh
approval, the approvals the user gave (catalog/approvals.yaml) and the tenant-wide exception of the EC tenants (D2).

catalog/service-accounts.yaml service_accounts.<name>.policy:
  ask_before    never           any test (EC tenants, qa2): heavy, destructive, indexing, cross-env confirmation
                load_over_5min  smoke and small tests without asking; load longer than 5 min or high load needs approval
                always          every use needs the user's approval for that use (an approval id of catalog/approvals.yaml)
  long_limit_s  live load-type runs planned longer than this need an explicit request for a long test (--allow-long)

Approvals (catalog/approvals.yaml) name the accounts and realms they cover and the tools they allow. Restricted tools
(e.g. creating currencies, user decision 2026-11-27) run only where an approval lifts the restriction.
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING, Any

from .. import catalog
from ..target import GuardError, Target, ec_account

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


def restricted_tools() -> dict[str, str]:
    return dict(_approvals_raw().get("restricted_tools") or {})


def covers(approval: dict[str, Any], account: str, realm: str) -> bool:
    return realm in ((approval.get("accounts") or {}).get(account) or [])


def approval_for(approval_id: str, account: str, realm: str) -> dict[str, Any]:
    found = approvals().get(approval_id)
    if found is None:
        raise PolicyError(f"No approval {approval_id!r} in catalog/approvals.yaml. Ask the user first, then record the "
                          "approval there (who, when, accounts, realms, tools).")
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


def check_tool(tool: str, side_effect: str, ec_only: bool, target: Target, approval_id: str | None) -> None:
    """Raise unless the session's account may run `tool` here."""
    account = target.service_account.name
    if side_effect == "forbidden":
        raise PolicyError(f"{tool} is forbidden: never sent.")
    if (ec_only or side_effect == "tenant-wide") and not (ec_account(account) and target.realm == "staging"):
        raise PolicyError(f"{tool} is tenant-wide or disruptive: only the EC accounts (rtpe-ec, rtpe-ec2, rtpe-ec3) in qa2 "
                          f"may run it ({DECISION}, D2); this session uses {account} in {target.realm}.")
    approval = approvals().get(approval_id) if approval_id else None
    if approval is not None and tool not in SESSION_TOOLS:
        allowed = approval_tools(approval, account)
        if allowed != "any" and tool not in allowed:
            raise PolicyError(f"{tool} is not covered by approval {approval_id} for {account} (it allows: "
                              f"{', '.join(allowed)}). Ask the user before any other use of this account.")
    reason = restricted_tools().get(tool)
    if reason:
        lifted = [a["id"] for a in approvals().values()
                  if tool in approval_tools(a, account) and covers(a, account, target.realm)]
        if not lifted:
            raise PolicyError(f"{tool} is restricted ({reason}); no approval of catalog/approvals.yaml lifts it for "
                              f"{account} in {target.realm}.")


def ec_tenant_wide() -> dict[str, str]:
    return dict(catalog.load("generic-client").get("ec_tenant_wide") or {})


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
