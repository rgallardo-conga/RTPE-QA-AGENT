"""Which cluster serves the agent's requests to each entrance, from where the agent runs and for which tenant.

An entrance is a realm's hosts for one namespace: POD = <service>.<realm>.<cloud>.com, PODPPS = <service>-pps.<realm>...
(uom and prontoui have one host for both: their PODPPS entrance). The cluster behind an entrance is not assumed: from the
agent's computer the qa2 (staging) hosts serve Control Developers' requests from the qa1s1 cluster (route-check
2026-12-01 and 2026-12-02), while the RTPE-EC tenant's requests through the same hosts land on qa2usc (route-check
2026-12-02, its three environments), so a measurement holds for the tenant it was made with (and, should a tenant's
environments ever disagree, for the environment). `rtpe-qa route-check` measures it (rtpe_qa.routecheck) and records it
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
          "# services: <cluster>/<namespace> per service (uom and prontoui have one host for both namespaces: the PODPPS entrance);\n"
          "# a service the tenant's route-checks never sent is not measured for it. services_from: the earlier route-check that\n"
          "# measured a service the latest one did not send.\n"
          "# environments: the latest measurement per environment of the tenant (account, cluster, run). While they agree the\n"
          "# tenant's measurement holds for each of its environments; if they differ, only for the environments measured.\n")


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


def environment_of(account: str | None) -> str | None:
    """The environment of an account of catalog/service-accounts.yaml (the RTPE-EC accounts share a tenant, not an environment)."""
    return ((catalog.load("service-accounts").get("service_accounts") or {}).get(account or "") or {}).get("environment_id")


def _environments(entry: dict[str, Any]) -> dict[str, Any]:
    """{environment id: measurement} of a tenant's entry; an entry written before environments were recorded
    (2026-12-01) holds one measurement, of its account's environment."""
    if "environments" in entry:
        return dict(entry.get("environments") or {})
    env_id = environment_of(entry.get("account"))
    return {env_id: {k: entry.get(k) for k in ("account", "cluster", "namespace", "verified_utc", "run")}} if env_id else {}


def _split(entry: dict[str, Any]) -> bool:
    """The tenant's environments landed on different clusters: a measurement then holds only for its environment."""
    return len({(e.get("cluster"), e.get("namespace")) for e in _environments(entry).values()}) > 1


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


def measured_at(realm: str, namespace: str, tenant: str | None, when_utc: str, *, origin_: str = "local",
                environment: str | None = None, service: str | None = None) -> dict[str, Any] | None:
    """The route-check of `tenant` at the entrance (from origin_) that holds for a run at when_utc: the latest made at or
    before it, else the first made after it (coordinator 2026-12-02: a run is measured wherever a route-check of its
    tenant and entrance exists). None without one. If the tenant's environments landed on different clusters, only a
    measurement of the run's own environment counts."""
    entry = tenants_of(_entrances(origin_).get(entrance_key(realm, namespace, service))).get(tenant or default_tenant())
    if not entry:
        return None
    if _split(entry):
        mine = _environments(entry).get(environment or "")
        found = [mine] if mine and mine.get("run") else []
    else:
        found = [m for m in [entry, *(entry.get("history") or [])] if m and m.get("run") and m.get("cluster")]
    if not found:
        return None
    found.sort(key=lambda m: str(m.get("verified_utc") or ""))
    before = [m for m in found if str(m.get("verified_utc") or "") <= when_utc]
    return dict(before[-1] if before else found[0])


def serving(realm: str, namespace: str = "PODPPS", service: str | None = None, *, env: Mapping[str, str] | None = None,
            origin_: str | None = None, tenant: str | None = None, environment: str | None = None) -> Serving:
    """The cluster and namespace that serve `service` (or the whole entrance) of `realm` for requests of `tenant` (default:
    the default account's) from the origin. The routing can depend on the tenant (verified-behavior
    serving-cluster-depends-on-tenant): a measurement applies only to the tenant it was made with; any other tenant gets
    the realm's own cluster, and `others` names what was measured for other tenants. If the tenant's environments landed
    on different clusters, only the measured `environment` counts."""
    o = origin_ or origin(env)
    key = entrance_key(realm, namespace, service)
    tenant = tenant or default_tenant()
    measured = tenants_of(_entrances(o).get(key))
    entry = measured.get(tenant)
    cluster = nominal_cluster(realm)
    ns = ((clusters().get(cluster or "") or {}).get("namespaces") or {}).get(key.split("/", 1)[1]) if cluster else None
    if entry and _split(entry):
        envs = _environments(entry)
        mine = envs.get(environment or "")
        if mine:
            basis = f"measured {str(mine.get('verified_utc') or '')[:10]}, {mine.get('run')} (for this environment only: " \
                    f"the environments of {tenant_label(tenant)} land on different clusters)"
            return Serving(o, key, mine.get("cluster"), mine.get("namespace"), basis, True, mine.get("verified_utc"),
                           mine.get("run"), tenant)
        places = sorted({f"{e.get('cluster')}/{e.get('namespace')}" for e in envs.values() if e.get("cluster")})
        basis = (f"nominal: the realm's own cluster; the environments of {tenant_label(tenant)} land on different clusters ("
                 + ", ".join(f"{e.get('account') or k}: {e.get('cluster')} {e.get('namespace')}" for k, e in envs.items())
                 + ") and this one was not measured")
        return Serving(o, key, cluster, ns, basis, tenant=tenant, others=tuple(places))
    if entry and service and entry.get("services") and service not in entry["services"]:
        # the tenant's route-checks of this entrance never sent this service (its own hosts): not measured for it
        places = sorted({(e.get("services") or {}).get(service) or f"{e.get('cluster')}/{e.get('namespace')}"
                         for e in measured.values() if e.get("cluster")})
        basis = (f"nominal: the realm's own cluster; {service} was not in {tenant_label(tenant)}'s route-checks of this "
                 f"entrance (the other services: {entry.get('cluster')} {entry.get('namespace')})")
        return Serving(o, key, cluster, ns, basis, tenant=tenant, others=tuple(places))
    if entry:
        per = (entry.get("services") or {}).get(service) if service else None
        cluster, ns = per.split("/", 1) if per else (entry.get("cluster"), entry.get("namespace"))
        run, when = entry.get("run"), entry.get("verified_utc")
        earlier = (entry.get("services_from") or {}).get(service) if service else None
        if earlier:  # measured by an earlier route-check of the tenant: the latest one did not send it
            run = earlier
            when = next((h.get("verified_utc") for h in entry.get("history") or [] if h.get("run") == earlier), when)
        basis = f"measured {str(when or '')[:10]}" + (f", {run}" if run else "") \
            + (f": {entry['how']}" if entry.get("how") and not run else "")
        return Serving(o, key, cluster, ns, basis, True, when, run, tenant)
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
        history.insert(0, {k: old.get(k) for k in ("account", "cluster", "namespace", "verified_utc", "run") if old.get(k)
                           or k == "run"})
    when = result.get("verified_utc") or datetime.now(timezone.utc).isoformat(timespec="seconds")
    environments = _environments(old) if old else {}
    env_id = result.get("environment_id") or environment_of(result.get("account"))
    if env_id:
        environments[env_id] = {"account": result.get("account"), "cluster": result["cluster"],
                                "namespace": result["namespace"], "verified_utc": when, "run": result.get("run")}
    services = dict(result.get("services") or {})
    carried: dict[str, str] = {}
    for s, place in ((old or {}).get("services") or {}).items():
        if s not in services and place and (old or {}).get("run"):  # not sent this time: kept from the route-check that sent it
            services[s] = place
            carried[s] = ((old or {}).get("services_from") or {}).get(s) or old["run"]  # type: ignore[index]
    entry = {"tenant": tenant_label(tenant), "account": result.get("account"),
             **({"environment": env_id} if env_id else {}),
             "cluster": result["cluster"], "namespace": result["namespace"],
             "verified_utc": when,
             "run": result.get("run"), "how": result.get("how"), "services": dict(sorted(services.items())),
             **({"services_from": dict(sorted(carried.items()))} if carried else {}),
             "environments": dict(sorted(environments.items())),
             "history": history[:HISTORY_MAX]}
    if result.get("note"):
        entry["note"] = result["note"]
    tenants[tenant] = entry
    kept = {k: v for k, v in (raw.get(result["entrance"]) or {}).items() if k == "probes"}
    raw[result["entrance"]] = {"tenants": dict(sorted(tenants.items())), **kept}
    origins[o]["entrances"] = dict(sorted(raw.items()))
    return _write(path, origins)


def _write(path: Any, origins: dict[str, Any]) -> Any:
    text = HEADER + yaml.safe_dump({"origins": origins}, sort_keys=False, default_flow_style=None, width=120, allow_unicode=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    catalog.load.cache_clear()
    return path


TENANT_FREE_PROBES = ("none", "malformed")  # no tenant in the request: one place for every tenant


def record_probe(result: dict[str, Any], path: Any = None) -> Any:
    """Where the security probes of one kind (no token, a malformed token, an unsigned JWT, another service's token) land
    through an entrance: `probes.<kind>` of the entrance (the tenant's routing does not say where a request without a
    valid token of that tenant goes). The kinds that carry the account (an unsigned JWT naming it, another service's
    valid token) are kept per tenant (`probes.<kind>.tenants.<tenant id>`)."""
    from pathlib import Path

    path = Path(path) if path else catalog.root() / "catalog" / "serving.yaml"
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}) or {}
    origins = data.setdefault("origins", {})
    for name, what in ORIGINS.items():
        origins.setdefault(name, {"what": what, "entrances": {}})
        origins[name].setdefault("entrances", {})
    raw = origins[result["origin"]]["entrances"]
    holder = raw.get(result["entrance"]) or {}
    if "tenants" not in holder:
        holder = {"tenants": tenants_of(holder)} if holder else {"tenants": {}}
    probes = dict(holder.get("probes") or {})
    entry = {"cluster": result["cluster"], "namespace": result["namespace"], "verified_utc": result["verified_utc"],
             "run": result["run"], "account": result.get("account"), "how": result.get("how"),
             "services": dict(sorted((result.get("services") or {}).items()))}
    kind = result["auth"]
    if kind in TENANT_FREE_PROBES:
        probes[kind] = entry
    else:
        tenant = result.get("tenant_id") or default_tenant()
        per = dict((probes.get(kind) or {}).get("tenants") or {})
        per[tenant] = {"tenant": tenant_label(tenant), **entry}
        probes[kind] = {"tenants": dict(sorted(per.items()))}
    holder["probes"] = dict(sorted(probes.items()))
    raw[result["entrance"]] = holder
    origins[result["origin"]]["entrances"] = dict(sorted(raw.items()))
    return _write(path, origins)


def probe_places(realm: str, namespace: str = "PODPPS", *, tenant: str | None = None, origin_: str = "local"
                 ) -> dict[str, dict[str, Any]]:
    """{probe kind: measurement} of the entrance for a tenant's security probes (catalog/serving.yaml probes): the
    tenant-free kinds for anyone, the others only as measured for that tenant."""
    probes = ((_entrances(origin_).get(entrance_key(realm, namespace)) or {}).get("probes")) or {}
    tenant = tenant or default_tenant()
    out = {}
    for kind, entry in probes.items():
        found = entry if kind in TENANT_FREE_PROBES else ((entry or {}).get("tenants") or {}).get(tenant)
        if found and found.get("cluster"):
            out[kind] = dict(found)
    return out
