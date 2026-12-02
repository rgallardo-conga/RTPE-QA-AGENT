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
    """The budget of `service` for load through an entrance: the serving cluster's capacity (rtpe_qa.routing); for a
    tenant whose routing was not measured, the stricter of every cluster it could land on."""
    service: str
    start_rps: float
    ceiling_rps: float
    serving: routing.Serving
    stricter_of: tuple[str, ...] = ()

    def text(self) -> str:
        if self.stricter_of:
            return (f"the stricter capacity of {', '.join(self.stricter_of)} (not measured for this tenant: "
                    f"{self.serving.text()})")
        return f"capacity of {self.serving.text()}"


def budget(realm: str, service: str, namespace: str, *, env: Mapping[str, str] | None = None,
           tenant: str | None = None, environment: str | None = None) -> Budget:
    """Start (p95) and ceiling of the cluster that serves `realm`/`namespace` for `service` and `tenant` (default: the
    default account's) and its `environment`. A realm without a measured or nominal cluster uses its own capacity entry.
    When the tenant's routing was not measured but another tenant's was (verified-behavior
    serving-cluster-depends-on-tenant), the requests may land on either cluster: the lower start and ceiling of them apply."""
    srv = routing.serving(realm, namespace, service, env=env, tenant=tenant, environment=environment)
    places = [(srv.capacity_realm, srv.kind, f"{srv.cluster} {srv.namespace}")] if srv.capacity_realm else [(realm, namespace, realm)]
    if not srv.measured:
        for other in srv.others:
            cluster, ns = other.split("/", 1)
            cap, kind = (routing.clusters().get(cluster) or {}).get("capacity"), routing.kind_of(cluster, ns)
            if cap and kind and (cap, kind) not in [(p[0], p[1]) for p in places]:
                places.append((cap, kind, f"{cluster} {ns}"))
    found = []
    for cap_realm, kind, label in places:
        try:
            entry = service_entry(cap_realm, service, kind)
        except GuardError:
            continue  # no such deployment there
        found.append((float((entry.get("budget") or {}).get("start_rps") or 1), limit_rps(cap_realm, service, kind), label))
    if not found:
        entry = service_entry(places[0][0], service, places[0][1])  # raises the usual error
    start, ceiling = min(f[0] for f in found), min(f[1] for f in found)
    return Budget(service, start, ceiling, srv, tuple(f[2] for f in found) if len(found) > 1 else ())


def check_rate(target: Target, service: str, rps: float, *, allow_above_budget: bool = False,
               env: Mapping[str, str] | None = None) -> float:
    """Raise unless `rps` of load against `service` fits the target. Returns the applicable limit (the ceiling of the
    cluster that serves the target's entrance for its tenant)."""
    if target.tier != "safe":
        raise GuardError(f"Load is not allowed in a {target.tier} realm ({target.realm}). Use qa1 or qa2.")
    b = budget(target.realm, service, target.namespace, env=env, tenant=target.service_account.tenant_id,
               environment=target.service_account.environment_id)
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
