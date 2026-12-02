"""Which cluster serves the agent's requests to each entrance, from where the agent runs and for which tenant.

An entrance is a realm's hosts for one namespace: POD = <service>.<realm>.<cloud>.com, PODPPS = <service>-pps.<realm>...
(uom and prontoui have one host for both: their PODPPS entrance). The cluster behind an entrance is not assumed: from the
agent's computer the qa2 (staging) hosts served Control Developers' requests from the qa1s1 cluster (route-check
2026-12-01), while RTPE-EC's requests through the same hosts landed on qa2usc (server-side comparison, 2026-12-02), so a
measurement holds for the tenant it was made with. `rtpe-qa route-check` measures it (rtpe_qa.routecheck) and records it
per origin, entrance and tenant in catalog/serving.yaml; load budgets (rtpe_qa.capacity), server-side comparisons
(rtpe_qa.observe), run reports (rtpe_qa.report, tool sessions) and verified-live (rtpe_qa.verified) follow it. Without
a measurement for the origin and tenant the realm's own (nominal) cluster applies, and the basis says so.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

import yaml

from . import catalog

ORIGINS = {"local": "this computer (the agent's network)", "ado": "an Azure DevOps agent (TF_BUILD set)"}
SHARED_HOST = ("uom", "prontoui")  # one host for both namespaces (catalog/realms.yaml hosts.no_pps_suffix)
HISTORY_MAX = 10
HEADER = ("# Which cluster serves the agent's requests to each entrance (a realm's hosts for one namespace), per origin (where the\n"
          "# requests come from) and tenant (the routing can differ per tenant). Written by `rtpe-qa route-check --record`\n"
          "# (rtpe_qa.routing): a read-only marker burst through the entrance with one account, then the request counters of\n"
          "# both clusters (catalog/observability.yaml clusters) say which pods received it. Read by rtpe_qa.routing: load\n"
          "# budgets (capacity of the serving cluster), rtpe-qa compare, run reports, verified-live. A tenant without a\n"
          "# measurement uses the realm's own cluster (nominal; budgets: the stricter of it and the clusters measured for other\n"
          "# tenants). Do not edit by hand.\n"
          "# services: <cluster>/<namespace> per service (uom and prontoui have one host for both namespaces: the PODPPS entrance).\n")


def origin(env: Mapping[str, str] | None = None) -> str:
    """Where the requests come from: RTPE_QA_ORIGIN, else `ado` on an Azure DevOps agent (TF_BUILD), else `local`."""
    env = os.environ if env is None else env
    chosen = (env.get("RTPE_QA_ORIGIN") or "").strip().lower()
    if chosen:
        if chosen not in ORIGINS:
            raise ValueError(f"RTPE_QA_ORIGIN must be one of {', '.join(ORIGINS)}, got {chosen!r}.")
        return chosen
    return "ado" if (env.get("TF_BUILD") or "").strip().lower() == "true" else "local"


def clusters() -> dict[str, Any]:
    return dict(catalog.load("observability").get("clusters") or {})


def nominal_cluster(realm: str) -> str | None:
    return next((name for name, c in clusters().items() if c.get("realm") == realm), None)


def entrance_key(realm: str, namespace: str, service: str | None = None) -> str:
    kind = "PODPPS" if service in SHARED_HOST else (namespace or "PODPPS").upper()
    return f"{realm}/{kind}"


def kind_of(cluster: str | None, namespace: str) -> str | None:
    """POD or PODPPS: the kind of a cluster's namespace."""
    for kind, ns in ((clusters().get(cluster or "") or {}).get("namespaces") or {}).items():
        if ns == namespace:
            return kind
    return None


@dataclass(frozen=True)
class Serving:
    origin: str
    entrance: str  # <realm>/<POD|PODPPS>
    cluster: str | None  # key of catalog/observability.yaml clusters (None: a realm without one)
    namespace: str | None
    basis: str
    measured: bool = False
    verified_utc: str | None = None
    run: str | None = None
    tenant: str | None = None  # the tenant of the requests: routing can differ per tenant
    others: tuple[str, ...] = ()  # <cluster>/<namespace> measured at this entrance for other tenants (not this one)

    @property
    def kind(self) -> str:
        return kind_of(self.cluster, self.namespace or "") or self.entrance.split("/", 1)[1]

    @property
    def prometheus(self) -> str | None:
        return (clusters().get(self.cluster or "") or {}).get("prometheus")

    @property
    def capacity_realm(self) -> str | None:
        return (clusters().get(self.cluster or "") or {}).get("capacity")

    def text(self) -> str:
        where = f"{self.cluster} {self.namespace}" if self.cluster else "unknown"
        return f"{where} ({self.basis}; from {ORIGINS.get(self.origin, self.origin)})"

    def as_dict(self) -> dict[str, Any]:
        return {k: (list(v) if isinstance(v, tuple) else v) for k, v in asdict(self).items() if v is not None and v != ()}


def default_tenant() -> str | None:
    """The tenant of the default account (control-developers): the one a command without an account means."""
    accounts = catalog.load("service-accounts")
    default = (accounts.get("selection") or {}).get("default_in_safe_realms")
    return ((accounts.get("service_accounts") or {}).get(default) or {}).get("tenant_id")


def tenant_label(tenant_id: str | None) -> str:
    for raw in (catalog.load("service-accounts").get("service_accounts") or {}).values():
        if raw.get("tenant_id") == tenant_id:
            return str(raw.get("tenant") or tenant_id)
    return str(tenant_id)


def _entrances(origin_: str) -> dict[str, Any]:
    data = catalog.load("serving") or {}
    return (((data.get("origins") or {}).get(origin_) or {}).get("entrances")) or {}


def tenants_of(holder: dict[str, Any] | None) -> dict[str, Any]:
    """{tenant id: measurement} of an entrance. An entry written before measurements were per tenant (2026-12-01) was
    measured with the default account (every route-check then used control-developers)."""
    holder = holder or {}
    if "tenants" in holder:
        return dict(holder.get("tenants") or {})
    return {default_tenant(): holder} if holder.get("cluster") else {}


def measurement_tenant(run: str | None) -> str | None:
    """The tenant a route-check measurement (its run tag) was made with: catalog/serving.yaml, current measurements and
    their history, every origin; None when the run is not there."""
    if not run:
        return None
    for o in ORIGINS:
        for holder in _entrances(o).values():
            for tenant, entry in tenants_of(holder).items():
                if entry.get("run") == run or any((h or {}).get("run") == run for h in entry.get("history") or []):
                    return tenant
    return None


def serving(realm: str, namespace: str = "PODPPS", service: str | None = None, *, env: Mapping[str, str] | None = None,
            origin_: str | None = None, tenant: str | None = None) -> Serving:
    """The cluster and namespace that serve `service` (or the whole entrance) of `realm` for requests of `tenant` (default:
    the default account's) from the origin. The routing can depend on the tenant (verified-behavior
    serving-cluster-depends-on-tenant): a measurement applies only to the tenant it was made with; any other tenant gets
    the realm's own cluster, and `others` names what was measured for other tenants."""
    o = origin_ or origin(env)
    key = entrance_key(realm, namespace, service)
    tenant = tenant or default_tenant()
    measured = tenants_of(_entrances(o).get(key))
    entry = measured.get(tenant)
    if entry:
        per = (entry.get("services") or {}).get(service) if service else None
        cluster, ns = per.split("/", 1) if per else (entry.get("cluster"), entry.get("namespace"))
        basis = f"measured {str(entry.get('verified_utc') or '')[:10]}" + (f", {entry['run']}" if entry.get("run") else "") \
            + (f": {entry['how']}" if entry.get("how") and not entry.get("run") else "")
        return Serving(o, key, cluster, ns, basis, True, entry.get("verified_utc"), entry.get("run"), tenant)
    cluster = nominal_cluster(realm)
    ns = ((clusters().get(cluster or "") or {}).get("namespaces") or {}).get(key.split("/", 1)[1]) if cluster else None
    others = tuple(sorted({f"{e.get('cluster')}/{e.get('namespace')}" for e in measured.values() if e.get("cluster")}))
    basis = "nominal: the realm's own cluster, not measured from this origin"
    if measured:
        basis = (f"nominal: the realm's own cluster, not measured for {tenant_label(tenant)} (measured for "
                 + ", ".join(f"{tenant_label(t)}: {e.get('cluster')} {e.get('namespace')}" for t, e in measured.items()) + ")")
    return Serving(o, key, cluster, ns, basis, tenant=tenant, others=others)


def record(result: dict[str, Any], path: Any = None) -> Any:
    """Write a route-check result into catalog/serving.yaml (the origin, entrance and tenant it measured): the cluster per
    service and for the entrance, with its date and run; the previous measurement of that tenant moves to `history`."""
    from pathlib import Path

    path = Path(path) if path else catalog.root() / "catalog" / "serving.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
    data = data or {}
    o = result["origin"]
    origins = data.setdefault("origins", {})
    for name, what in ORIGINS.items():
        origins.setdefault(name, {"what": what, "entrances": {}})
        origins[name].setdefault("entrances", {})
    raw = origins[o]["entrances"]
    tenants = tenants_of(raw.get(result["entrance"]))
    tenant = result.get("tenant_id") or default_tenant()
    old = tenants.get(tenant)
    history = list((old or {}).get("history") or [])
    if old and not (old.get("run") and old.get("run") == result.get("run")):  # a re-analysis of the same run replaces it
        history.insert(0, {k: old.get(k) for k in ("cluster", "namespace", "verified_utc", "run")})
    entry = {"tenant": tenant_label(tenant), "account": result.get("account"),
             "cluster": result["cluster"], "namespace": result["namespace"],
             "verified_utc": result.get("verified_utc") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "run": result.get("run"), "how": result.get("how"), "services": dict(sorted(result.get("services", {}).items())),
             "history": history[:HISTORY_MAX]}
    if result.get("note"):
        entry["note"] = result["note"]
    tenants[tenant] = entry
    raw[result["entrance"]] = {"tenants": dict(sorted(tenants.items()))}
    origins[o]["entrances"] = dict(sorted(raw.items()))
    text = HEADER + yaml.safe_dump({"origins": origins}, sort_keys=False, default_flow_style=None, width=120, allow_unicode=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    catalog.load.cache_clear()
    return path
