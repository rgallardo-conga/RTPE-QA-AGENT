"""Target resolution and guards.

A Target says exactly where a run goes: realm, cloud, namespace, tenant and service account. It is
built only from the catalogs and only if every guard passes:

* the realm must be known and enabled (catalog/realms.yaml: enabled_now),
* preview needs ALLOW_PREVIEW=true, prod needs ALLOW_PROD=true,
* preview and prod only accept the realm's own smoke account and smoke-type suites,
* read-only realms only accept the health check,
* the service account must be registered for the realm and suit the suite (and dataset).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from typing import Any, Mapping

from . import catalog

NAMESPACES = ("POD", "PODPPS")
SUITES = (
    "health",
    "smoke",
    "functional",
    "e2e",
    "load",
    "performance",
    "soak",
    "spike",
    "customer_like",
    "heavy",
)
NON_SAFE_SUITES = ("health", "smoke", "functional", "e2e")
# suite -> purpose a service account must list
SUITE_PURPOSE = {
    "health": "smoke",
    "smoke": "smoke",
    "functional": "functional",
    "e2e": "e2e",
    "load": "load",
    "performance": "performance",
    "soak": "soak",
    "spike": "load",
    "customer_like": "customer_like",
}
SMOKE_PURPOSES = ("smoke", "functional", "e2e")


class GuardError(Exception):
    """A guard refused the request."""


class NeedsChoice(GuardError):
    """More than one service account is valid: the user must choose."""

    def __init__(self, candidates: list["ServiceAccount"]):
        self.candidates = candidates
        names = ", ".join(c.name for c in candidates)
        super().__init__(f"More than one service account is valid ({names}). Choose one with --service-account.")


@dataclass(frozen=True)
class ServiceAccount:
    name: str
    id: str
    tenant_id: str | None
    environment_id: str | None
    realms: tuple[str, ...]
    datasets: tuple[str, ...]
    purpose: tuple[str, ...]
    # (realm, tenant_id, environment_id, denied services) where they differ by realm
    by_realm: tuple[tuple[str, str | None, str | None, tuple[tuple[str, str], ...]], ...] = ()
    denied: tuple[tuple[str, str], ...] = ()  # (service, evidence): no grant for that service's application in this realm

    def in_realm(self, realm: str) -> "ServiceAccount":
        """The account with the ids and the denied services cataloged for that realm (by_realm), when there are any."""
        for name, tenant_id, environment_id, denied in self.by_realm:
            if name == realm:
                return replace(self, tenant_id=tenant_id or self.tenant_id, environment_id=environment_id or self.environment_id,
                               denied=denied)
        return self

    def denied_reason(self, service: str) -> str | None:
        """Why this account may not call the service here (an account gap verified live), or None."""
        return dict(self.denied).get(service)


@dataclass(frozen=True)
class Target:
    realm: str
    alias: str | None
    cloud: str
    tier: str
    namespace: str
    service_account: ServiceAccount
    suite: str

    @property
    def domain(self) -> str:
        return "proscloud.com" if self.cloud == "proscloud" else "congacloud.com"

    @property
    def login_host(self) -> str:
        return f"login.{self.realm}.{self.domain}"

    @property
    def auth_url(self) -> str:
        return f"https://{self.login_host}"

    def host_service(self, service: str) -> str:
        """Service name as it appears in the host and in the OAuth scope (prontoui -> rtpe)."""
        overrides = catalog.load("realms")["hosts"]["host_name_overrides"]
        return overrides.get(service, service)

    def service_base_url(self, service: str) -> str:
        no_pps = catalog.load("realms")["hosts"]["no_pps_suffix"]
        host_service = self.host_service(service)
        use_pps = self.namespace == "PODPPS" and service not in no_pps
        suffix = "-pps" if use_pps else ""
        return f"https://{host_service}{suffix}.{self.realm}.{self.domain}/api"

    def describe(self, use: str | None = None) -> str:
        """use: what will run, when it is not the command in progress (a planned command): the approval line says
        whether the approval in effect covers it."""
        from . import routing

        sa = self.service_account
        shown_alias = f" (alias {self.alias})" if self.alias else ""
        lines = [
            f"realm            : {self.realm}{shown_alias}",
            f"cloud / tier     : {self.cloud} / {self.tier}",
            f"namespace        : {self.namespace}",
            f"served by        : {routing.serving(self.realm, self.namespace, tenant=sa.tenant_id, environment=sa.environment_id).text()}",
            f"suite            : {self.suite}",
            f"tenant           : {sa.tenant_id or 'n/a'}",
            f"environment      : {sa.environment_id or 'n/a'}",
            f"service account  : {sa.name} ({sa.id})",
        ]
        if needs_approval(sa.name):  # user decision 2026-11-28: ask before every use of this account
            from .tools import tenancy

            lines.append(f"approval         : {tenancy.approval_notice(sa.name, self.realm, use)}")
        lines.append(f"login host       : {self.login_host}")
        return "\n".join(lines)


# ----------------------------------------------------------------------------- catalogs


def load_service_accounts() -> dict[str, ServiceAccount]:
    data = catalog.load("service-accounts")
    accounts: dict[str, ServiceAccount] = {}
    for name, raw in data["service_accounts"].items():
        datasets = raw.get("datasets")
        accounts[name] = ServiceAccount(
            name=name,
            id=raw["id"],
            tenant_id=raw.get("tenant_id"),
            environment_id=raw.get("environment_id"),
            realms=tuple(raw.get("realms", ())),
            datasets=tuple(datasets) if isinstance(datasets, list) else (),
            purpose=tuple(raw.get("purpose", ())),
            by_realm=tuple((r, (v or {}).get("tenant_id"), (v or {}).get("environment_id"),
                            tuple(((v or {}).get("denied_services") or {}).items()))
                           for r, v in (raw.get("by_realm") or {}).items()),
        )
    known_ids = {a.id for a in accounts.values()}
    for key, raw in (data.get("smoke_by_realm") or {}).items():
        sa_id = raw["service_account"]
        if sa_id in known_ids:
            continue  # e.g. staging/qa1s1 smoke account is already registered as "smoke-test"
        realms = tuple(key.split("_"))
        tenant = raw.get("tenant") or raw.get("tenant_env")
        name = f"smoke-{realms[0]}"
        accounts[name] = ServiceAccount(
            name=name,
            id=sa_id,
            tenant_id=tenant,
            environment_id=raw.get("tenant_env") or tenant,
            realms=realms,
            datasets=(),
            purpose=SMOKE_PURPOSES,
        )
    return accounts


def canonical_realm(name: str) -> tuple[str, str | None, dict[str, Any]]:
    """Returns (canonical realm, alias used or None, realm info)."""
    data = catalog.load("realms")
    raw = (name or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9.-]+", raw):
        raise GuardError(f"Invalid realm {name!r}: only lowercase letters, digits, '.' and '-' are allowed.")
    aliases = data.get("aliases", {})
    canonical = aliases.get(raw, raw)
    realms = data["realms"]
    if canonical not in realms:
        raise GuardError(f"Unknown realm {name!r}. Known: {', '.join(sorted(realms))}.")
    alias = raw if canonical != raw else next((a for a, c in aliases.items() if c == canonical), None)
    return canonical, alias, realms[canonical]


def enabled_realms() -> set[str]:
    data = catalog.load("realms")
    aliases = data.get("aliases", {})
    return {aliases.get(r, r) for r in data.get("enabled_now", [])}


def _flag(env: Mapping[str, str], name: str) -> bool:
    return (env.get(name) or "").strip().lower() == "true"


# ----------------------------------------------------------------------------- selection


def candidates(realm: str, tier: str, suite: str, dataset: str | None = None) -> list[ServiceAccount]:
    accounts = [a for a in load_service_accounts().values() if realm in a.realms]
    if tier != "safe":
        return [a for a in accounts if any(p in SMOKE_PURPOSES for p in a.purpose)]
    if suite == "heavy":
        pool = set(catalog.load("service-accounts")["ec_pool"]["members"])
        return [a for a in accounts if a.name in pool]
    purpose = SUITE_PURPOSE.get(suite)
    if purpose is None:
        raise GuardError(f"Unknown suite {suite!r}. Known: {', '.join(SUITES)}.")
    found = [a for a in accounts if purpose in a.purpose]
    if dataset:
        found = [a for a in found if dataset in a.datasets]
    return found


def needs_approval(name_or_id: str | None) -> bool:
    """The account needs the user's approval before every use (catalog/service-accounts.yaml policy ask_before: always,
    user decision 2026-11-28): company-p, global-platform-qe, smoke-test. An account the catalog does not list counts as
    one (fail closed)."""
    for name, raw in catalog.load("service-accounts")["service_accounts"].items():
        if name_or_id in (name, raw.get("id")):
            return (raw.get("policy") or {}).get("ask_before", "always") == "always"
    return True


def approval_needed(names: list[str], what: str = "this realm, suite and dataset") -> str:
    """The message when only accounts that need the user's approval before every use fit: no default picks them."""
    who = ", ".join(names)
    verb = "needs" if len(names) == 1 else "need"
    return (f"only {who} fit{'s' if len(names) == 1 else ''} {what}, and {who} {verb} the user's approval before every use "
            "(user decision 2026-11-28), so no default picks "
            f"{'it' if len(names) == 1 else 'them'}: ask the user, record the approval in catalog/approvals.yaml, then run "
            f"with --service-account {names[0]} --approval <id>")


def choose(found: list[ServiceAccount], requested: str | None, default: str | None = None) -> ServiceAccount:
    if requested:
        for account in found:
            if requested in (account.name, account.id):
                return account
        valid = ", ".join(a.name for a in found) or "none"
        raise GuardError(f"Service account {requested!r} is not valid for this realm/suite/dataset. Valid: {valid}.")
    if not found:
        raise GuardError("No service account is registered for this realm, suite and dataset (see catalog/service-accounts.yaml).")
    free = [a for a in found if not needs_approval(a.name)]  # a default never picks an account that asks before every use
    if not free:
        message = approval_needed([a.name for a in found])
        raise GuardError(message[0].upper() + message[1:] + ".")
    if len(free) > 1:
        for account in free:
            if account.name == default:
                return account
        raise NeedsChoice(free)
    return free[0]


def default_account(tier: str) -> str | None:
    """The default account for safe realms (catalog: selection.default_in_safe_realms)."""
    if tier != "safe":
        return None
    return catalog.load("service-accounts").get("selection", {}).get("default_in_safe_realms")


def ec_account(name_or_id: str | None) -> bool:
    """True for a member of the EC pool (by name or id): an explicitly chosen EC account means the heavy target."""
    if not name_or_id:
        return False
    accounts = catalog.load("service-accounts")
    return any(name_or_id in (n, accounts["service_accounts"][n]["id"]) for n in accounts["ec_pool"]["members"])


def resolve_target(
    realm: str,
    *,
    suite: str,
    namespace: str = "PODPPS",
    service_account: str | None = None,
    dataset: str | None = None,
    cloud: str | None = None,
    env: Mapping[str, str] | None = None,
    enabled: set[str] | None = None,
) -> Target:
    env = os.environ if env is None else env
    canonical, alias, info = canonical_realm(realm)

    allowed = enabled_realms() if enabled is None else enabled
    if canonical not in allowed:
        raise GuardError(
            f"Realm {canonical!r} is not enabled yet (enabled: {', '.join(sorted(allowed))}). "
            "Enable it in catalog/realms.yaml (enabled_now) after review."
        )

    tier = info["tier"]
    if tier == "preview" and not _flag(env, "ALLOW_PREVIEW"):
        raise GuardError(f"Realm {canonical!r} is a PREVIEW realm. Blocked unless ALLOW_PREVIEW=true.")
    if tier == "prod" and not _flag(env, "ALLOW_PROD"):
        raise GuardError(f"Realm {canonical!r} is a PRODUCTION realm. Blocked unless ALLOW_PROD=true.")

    if suite not in SUITES:
        raise GuardError(f"Unknown suite {suite!r}. Known: {', '.join(SUITES)}.")
    if info.get("read_only_only") and suite != "health":
        raise GuardError(f"Realm {canonical!r} is read-only: only the 'health' suite is allowed.")
    if tier != "safe" and suite not in NON_SAFE_SUITES:
        raise GuardError(f"Suite {suite!r} is not allowed in a {tier} realm. Allowed: {', '.join(NON_SAFE_SUITES)}.")

    namespace = (namespace or "").upper()
    if namespace not in NAMESPACES:
        raise GuardError(f"Invalid namespace {namespace!r}. Use POD or PODPPS.")

    realm_cloud = info.get("cloud")
    if realm_cloud in (None, "unknown"):
        if not cloud:
            raise GuardError(f"The cloud of realm {canonical!r} is not cataloged. Pass --cloud proscloud|congacloud.")
        realm_cloud = cloud
    elif cloud and cloud != realm_cloud:
        raise GuardError(f"Realm {canonical!r} belongs to {realm_cloud}, not {cloud}.")
    if realm_cloud not in ("proscloud", "congacloud"):
        raise GuardError(f"Invalid cloud {realm_cloud!r}.")

    account = choose(candidates(canonical, tier, suite, dataset), service_account, default_account(tier)).in_realm(canonical)
    return Target(
        realm=canonical,
        alias=alias,
        cloud=realm_cloud,
        tier=tier,
        namespace=namespace,
        service_account=account,
        suite=suite,
    )
