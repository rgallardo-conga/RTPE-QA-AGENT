"""Load budget per realm/service/namespace, from catalog/capacity.yaml (built from Prometheus, last 30 days).

* Load is only allowed in safe realms (qa1, qa2). Preview/prod budgets are informative only.
* The budget is the capacity of the cluster that serves the entrance for the agent's requests (rtpe_qa.routing,
  catalog/serving.yaml): from the agent's computer the qa2 hosts use qa1s1's capacity (`budget`).
* A requested rate above the budget ceiling is refused unless the caller explicitly allows it.
* Recipes ramp from start_rps by x1.5 per stage up to the ceiling, stopping when a gate breaks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from . import catalog, routing
from .target import GuardError, Target, canonical_realm

DEPLOYMENTS = {
    "evaluation": "evaluation-service",
    "dimension": "dimension-service",
    "lookup": "lookup-service",
    "conversion": "conversion-service",
    "uom": "uom-management-service",
    "prontoui": "pronto-ui-service",
    "cache-broker": "cache-broker-service",
}
NAMESPACE_NAMES = {"POD": ("pod", "pods1"), "PODPPS": ("podpps", "podppss1")}
UNKNOWN_COST_LIMIT_RPS = 5.0  # when the last month's traffic is too low to estimate cost per request


def realm_entry(realm: str) -> dict[str, Any]:
    canonical, _alias, _info = canonical_realm(realm)
    realms = catalog.load("capacity")["realms"]
    if canonical not in realms:
        raise GuardError(f"No capacity data for realm {canonical!r} (catalog/capacity.yaml).")
    return realms[canonical]


def service_entry(realm: str, service: str, namespace: str) -> dict[str, Any]:
    deployment = DEPLOYMENTS.get(service)
    if deployment is None:
        raise GuardError(f"Unknown service {service!r}. Known: {', '.join(DEPLOYMENTS)}.")
    services = realm_entry(realm)["services"]
    for ns in NAMESPACE_NAMES.get(namespace.upper(), ()):
        key = f"{deployment}/{ns}"
        if key in services:
            return services[key]
    raise GuardError(f"No capacity data for {service} in namespace {namespace} of realm {realm!r}.")


def limit_rps(realm: str, service: str, namespace: str) -> float:
    budget = service_entry(realm, service, namespace).get("budget") or {}
    ceiling = budget.get("ceiling_rps")
    return float(ceiling) if ceiling is not None else UNKNOWN_COST_LIMIT_RPS


@dataclass(frozen=True)
class Budget:
    """The budget of `service` for load through an entrance: the serving cluster's capacity (rtpe_qa.routing)."""
    service: str
    start_rps: float
    ceiling_rps: float
    serving: routing.Serving

    def text(self) -> str:
        return f"capacity of {self.serving.text()}"


def budget(realm: str, service: str, namespace: str, *, env: Mapping[str, str] | None = None) -> Budget:
    """Start (p95) and ceiling of the cluster that serves `realm`/`namespace` for `service`; a realm without a measured or
    nominal cluster uses its own capacity entry."""
    srv = routing.serving(realm, namespace, service, env=env)
    cap_realm, kind = (srv.capacity_realm, srv.kind) if srv.capacity_realm else (realm, namespace)
    entry = service_entry(cap_realm, service, kind)
    start = float((entry.get("budget") or {}).get("start_rps") or 1)
    return Budget(service, start, limit_rps(cap_realm, service, kind), srv)


def check_rate(target: Target, service: str, rps: float, *, allow_above_budget: bool = False,
               env: Mapping[str, str] | None = None) -> float:
    """Raise unless `rps` of load against `service` fits the target. Returns the applicable limit (the ceiling of the
    cluster that serves the target's entrance)."""
    if target.tier != "safe":
        raise GuardError(f"Load is not allowed in a {target.tier} realm ({target.realm}). Use qa1 or qa2.")
    b = budget(target.realm, service, target.namespace, env=env)
    if rps > b.ceiling_rps and not allow_above_budget:
        raise GuardError(
            f"{rps} rps against {service} ({target.namespace}) in {target.realm} is above the budget ceiling "
            f"of {b.ceiling_rps} rps of {b.text()} (catalog/capacity.yaml). Ramp up instead, or allow it explicitly."
        )
    return b.ceiling_rps


def ramp(start: float, ceiling: float, factor: float = 1.5) -> list[float]:
    """Stages from start to ceiling, multiplying by `factor` each time, always ending at the ceiling."""
    if start <= 0 or ceiling <= 0:
        raise ValueError("start and ceiling must be positive")
    stages: list[float] = []
    value = min(start, ceiling)
    while value < ceiling:
        stages.append(round(value, 1))
        value *= factor
    stages.append(round(ceiling, 1))
    return stages


def format_realm(realm: str, service: str | None = None) -> str:
    entry = realm_entry(realm)
    nodes = entry["nodes_hosting_rtpe"]
    lines = [
        f"{realm} ({entry.get('alias') or '-'}, {entry['tier']}): {nodes.get('count')} nodes, "
        f"scheduling headroom {entry.get('scheduling_headroom_cores')} cores",
        f"  {'service/namespace':<34} {'pods':>4} {'cpu/pod':>7} {'rps avg':>8} {'rps p95':>8} {'rps max':>8} "
        f"{'p99 s':>6} {'start':>6} {'ceiling':>8}",
    ]
    wanted = DEPLOYMENTS.get(service, service) if service else None
    for key, value in entry["services"].items():
        if wanted and not key.startswith(f"{wanted}/"):
            continue
        observed, budget = value["observed"], value.get("budget") or {}
        cpu = observed.get("cpu_lim", observed.get("cpu_req"))
        lines.append(
            f"  {key:<34} {str(observed.get('replicas', '-')):>4} {str(cpu):>7} {str(observed.get('rps_avg', '-')):>8} "
            f"{str(observed.get('rps_p95', '-')):>8} {str(observed.get('rps_max', '-')):>8} "
            f"{str(observed.get('p99_s', '-')):>6} {str(budget.get('start_rps', '-')):>6} {str(budget.get('ceiling_rps', '-')):>8}"
        )
    if entry["tier"] != "safe":
        lines.append("  (preview/prod: informative only; the agent sends no load here)")
    return "\n".join(lines)
