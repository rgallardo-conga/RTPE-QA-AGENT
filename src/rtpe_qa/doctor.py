"""`rtpe-qa doctor`: checks that this machine can run the agent against a realm.

Prints OK / WARN / FAIL / SKIP per check. Never prints tokens, key contents or key directories.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Callable, Mapping

from . import catalog
from .auth import AuthError, load_private_key
from .http import Http
from .observability.prometheus import PromError, for_realm
from .redact import redact_path
from .target import GuardError, NeedsChoice, resolve_target


@dataclass(frozen=True)
class Check:
    name: str
    status: str  # OK, WARN, FAIL, SKIP
    detail: str


def _safe(name: str, fn: Callable[[], tuple[str, str]]) -> Check:
    try:
        status, detail = fn()
    except Exception as exc:  # noqa: BLE001 - a doctor must never crash
        return Check(name, "FAIL", f"{type(exc).__name__}: {exc}")
    return Check(name, status, detail)


def run_doctor(
    realm: str,
    *,
    namespace: str = "PODPPS",
    service_account: str | None = None,
    cloud: str | None = None,
    offline: bool = False,
    env: Mapping[str, str] | None = None,
    http: Http | None = None,
) -> list[Check]:
    env = os.environ if env is None else env
    http = http or Http(dry_run=False, timeout=15.0)
    checks: list[Check] = []

    v = sys.version_info
    checks.append(Check("python", "OK" if v >= (3, 12) else "FAIL", f"{v.major}.{v.minor}.{v.micro}"))

    def catalogs() -> tuple[str, str]:
        for name in catalog.CATALOG_FILES:
            catalog.load(name)
        return "OK", f"{len(catalog.CATALOG_FILES)} catalog files load"

    checks.append(_safe("catalogs", catalogs))

    holder: dict = {}

    def target() -> tuple[str, str]:
        try:
            resolved = resolve_target(
                realm, suite="health", namespace=namespace, service_account=service_account, cloud=cloud, env=env
            )
        except NeedsChoice as exc:
            return "FAIL", f"{exc} Candidates: {', '.join(c.name for c in exc.candidates)}"
        except GuardError as exc:
            return "FAIL", str(exc)
        holder["target"] = resolved
        return "OK", f"{resolved.realm} on {resolved.cloud} ({resolved.tier}), account {resolved.service_account.name}"

    checks.append(_safe("target", target))

    def key() -> tuple[str, str]:
        path = env.get("PRIVATE_KEY_PATH")
        if not path:
            return "FAIL", "PRIVATE_KEY_PATH is not set (set it to the PEM file path)"
        load_private_key(path)
        return "OK", f"RSA key loaded from {redact_path(path)}"

    checks.append(_safe("private key", key))

    resolved = holder.get("target")
    if offline or resolved is None:
        reason = "offline mode" if offline else "no target"
        for name in ("login host", "prometheus", "grafana"):
            checks.append(Check(name, "SKIP", reason))
        return checks

    def login() -> tuple[str, str]:
        response = http.request("GET", resolved.auth_url + "/")
        return "OK", f"{resolved.login_host} answered HTTP {response.status_code}"

    checks.append(_safe("login host", login))

    def prometheus() -> tuple[str, str]:
        try:
            client = for_realm(resolved.realm, http, env)
            return "OK", f"{client.count_targets()} targets up"
        except PromError as exc:
            return "WARN", str(exc)

    checks.append(_safe("prometheus", prometheus))

    def grafana() -> tuple[str, str]:
        base = catalog.load("observability").get("grafana_endpoints", {}).get(resolved.realm)
        if not base:
            return "SKIP", "no Grafana cataloged for this realm"
        response = http.request("GET", f"{base}/api/health")
        return ("OK" if response.status_code == 200 else "WARN"), f"{base} answered HTTP {response.status_code}"

    grafana_check = _safe("grafana", grafana)
    if grafana_check.status == "FAIL":  # Grafana is optional
        grafana_check = Check("grafana", "WARN", grafana_check.detail)
    checks.append(grafana_check)
    return checks


def format_checks(checks: list[Check]) -> str:
    return "\n".join(f"  {c.status:<5} {c.name:<12} {c.detail}" for c in checks)


def exit_code(checks: list[Check]) -> int:
    return 1 if any(c.status == "FAIL" for c in checks) else 0
