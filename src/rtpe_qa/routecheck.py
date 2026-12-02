"""rtpe-qa route-check: which cluster serves an entrance (a realm's hosts for one namespace) for the agent's requests.

Coordinator instruction 2026-12-01, after the user's request to be able to test and validate which pods the agent's
requests reach: a short, low-rate, read-only marker burst goes through the entrance (catalog/route-check.yaml: GETs of
dataset values, plus a run-tagged name that answers 404, at most 5 rps per service for at most 2 min), then the counters
of every deployment it could land on, on both clusters (catalog/observability.yaml clusters; only the qa1s1 and qa2usc
Prometheus are read), say which pods received it:
- conversion, dimension, evaluation, lookup: the Dropwizard Jetty GET and 4xx counters (the marker sends only GETs, and
  its run-tagged 404s make a near-noise-free channel); a candidate whose requests moved while its GETs or 4xx stayed flat
  got someone else's traffic and is reported as such, not as the marker;
- uom, prontoui (no request counters): the bytes their pods transmit (/resources is sent uncompressed: about 80 KB each).
The counted window runs from `before_s` before the marker to `after_s` after it (60-s scrapes on qa1s1); its increase is
compared with the median of equal windows before it (windows holding another route-check burst are skipped). A candidate
that received about what was sent (serves_share) serves the entrance. `--record` writes the result to catalog/serving.yaml
(rtpe_qa.routing) for the origin the marker came from. The marker and the analysis are separable: a burst sent where the
Prometheus cannot be read (for example from an ADO agent) is analyzed later with `--analyze <testid>`.
"""

from __future__ import annotations

import json
import math
import statistics
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

import httpx

from . import capacity, catalog, load, readload, routing
from .generic import GenericClient
from .observability.prometheus import PromClient, PromError
from .target import GuardError

KIND = "route-check"


def config() -> dict[str, Any]:
    return catalog.load("route-check")


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


# ----------------------------------------------------------------------------- the marker


@dataclass
class MarkerEndpoint(readload.Endpoint):
    identity: bool = False  # sent with Accept-Encoding: identity (the transmitted bytes are the marker)

    def to_k6(self) -> dict[str, Any]:
        out = super().to_k6()
        if self.identity:
            for v in out["variants"]:
                v.setdefault("headers", {})["Accept-Encoding"] = "identity"
        return out

    @property
    def marker_404(self) -> bool:
        return self.key.endswith("#404")


def candidates(service: str) -> list[tuple[str, str]]:
    """(cluster, namespace) of every deployment of `service` the entrance could land on, on both clusters."""
    out = []
    kinds = ("PODPPS",) if service in routing.SHARED_HOST else ("POD", "PODPPS")
    for name, c in routing.clusters().items():
        for kind in kinds:
            ns = (c.get("namespaces") or {}).get(kind)
            try:
                if ns:
                    capacity.service_entry(c["capacity"], service, kind)
                    out.append((name, ns))
            except GuardError:  # no such deployment on that cluster
                continue
    return out


def service_rate(service: str, requested: float) -> tuple[float, str]:
    """The marker rate of a service: at most the requested rate, rate_max_rps and the lowest budget ceiling of every
    deployment it could land on (so the burst fits whichever serves it)."""
    cfg = config()
    ceilings = []
    for name, ns in candidates(service):
        c = routing.clusters()[name]
        ceilings.append((capacity.limit_rps(c["capacity"], service, routing.kind_of(name, ns) or "PODPPS"), f"{name} {ns}"))
    low = min(ceilings) if ceilings else (capacity.UNKNOWN_COST_LIMIT_RPS, "no capacity data")
    top = float(cfg["limits"]["rate_max_rps"])
    rate = min(requested, top, low[0])
    return rate, f"min({requested:g} requested, {top:g} max, {low[0]:g} = the lowest budget ceiling, {low[1]})"


def build_markers(client: GenericClient, services: list[str], dataset: str, tag: str) -> dict[str, list[MarkerEndpoint]]:
    specs = (config().get("markers") or {}).get(dataset)
    if not specs:
        raise GuardError(f"catalog/route-check.yaml has no marker for dataset {dataset}.")
    static = {**((catalog.load("sweep").get("datasets") or {}).get(dataset) or {}).get("static", {}), "tag": tag}

    def render(value: Any) -> Any:
        if isinstance(value, str):
            for k, v in static.items():
                value = value.replace("${" + k + "}", str(v))
            return value
        return {k: render(v) for k, v in value.items()} if isinstance(value, dict) else value

    out: dict[str, list[MarkerEndpoint]] = {}
    for service in services:
        if service not in specs:
            raise GuardError(f"catalog/route-check.yaml has no marker for {service} ({dataset}).")
        eps = []
        for spec in specs[service]:
            planned = client.plan(service, spec["op"], path=render(spec.get("path") or {}))
            if planned.operation.method != "GET":  # the analysis reads the GET counter: the marker is GETs only
                raise GuardError(f"route-check marker {service}.{spec['op']} is {planned.operation.method}: markers are GETs.")
            accept = tuple(spec.get("accept") or ()) or readload.OK_2XX
            key = f"{service}.{spec['op']}" + ("#404" if 404 in accept else "")
            eps.append(MarkerEndpoint(key, "negative" if 404 in accept else "dataset", [planned], accept, "route-check marker",
                                      identity=bool(spec.get("identity"))))
        out[service] = eps
    return out


def slots(markers: dict[str, list[MarkerEndpoint]], rates: dict[str, float], slot_rps: float) -> list[MarkerEndpoint]:
    """The k6 endpoint list: a service gets floor(rate / slot_rps) slots (at least one), its markers in turn, the services
    interleaved so every service's rate is steady."""
    entries = []
    for service, eps in markers.items():
        k = max(1, int(rates[service] / slot_rps + 1e-9))
        entries += [((i + 0.5) / k, service, eps[i % len(eps)]) for i in range(k)]
    return [e for _, _, e in sorted(entries, key=lambda x: (x[0], x[1]))]


@dataclass
class Plan:
    realm: str
    namespace: str
    entrance: str
    origin: str
    dataset: str
    services: list[str]
    markers: dict[str, list[MarkerEndpoint]]
    rates: dict[str, dict[str, Any]]
    slot_list: list[MarkerEndpoint]
    duration: str
    testid: str
    skipped: dict[str, str]

    @property
    def total_rps(self) -> float:
        return len(self.slot_list) * float(config()["slot_rps"])

    def describe(self) -> str:
        w = config()["window"]
        secs = load.seconds(self.duration)
        lines = [f"entrance         : {self.entrance} (the {self.realm} hosts for {self.namespace}), from {routing.ORIGINS[self.origin]}",
                 f"marker           : {secs} s at {self.total_rps:g} rps in total, read-only GETs ({self.dataset}), k6 "
                 f"constant arrival rate; one verification pass first",
                 "rates per service:"]
        for s in self.services:
            r = self.rates[s]
            lines.append(f"  {s:<11} {r['rate_rps']:g} rps  ({r['why']}; {r['slots']} slots of {config()['slot_rps']} rps)")
        for s, why in self.skipped.items():
            lines.append(f"  {s:<11} not sent: {why}")
        lines.append("markers:")
        for s in self.services:
            for e in self.markers[s]:
                lines.append(f"  {e.key:<38} GET {e.variants[0].url}  expects {e.accept_text()}"
                             + ("  (uncompressed)" if e.identity else ""))
        lines.append("counted          : every deployment it could land on: "
                     + "; ".join(f"{s}: " + ", ".join(f"{c} {n}" for c, n in candidates(s)) for s in self.services))
        lines.append(f"window           : from {w['before_s']} s before the marker to {w['after_s']} s after it, read "
                     f"{w['settle_s']} s later; baseline = median of {w['baseline_windows']} equal windows before it")
        lines.append(f"testid           : {self.testid}")
        return "\n".join(lines)


def plan(client: GenericClient, *, services: list[str] | None, rate: float | None, duration: str | None, dataset: str,
         env: Mapping[str, str] | None = None) -> Plan:
    target = client.target
    if target.tier != "safe":
        raise GuardError(f"route-check sends a marker burst: only safe realms (qa1, qa2), not {target.realm}.")
    cfg = config()
    duration = duration or cfg["defaults"]["duration"]
    if load.seconds(duration) > int(cfg["limits"]["duration_max_s"]):
        raise GuardError(f"route-check: a marker burst lasts at most {cfg['limits']['duration_max_s']} s, not {duration}.")
    wanted = services or [*cfg["counter_services"], *cfg["net_services"]]
    skipped = {}
    chosen = []
    for s in wanted:
        if s in routing.SHARED_HOST and target.namespace != "PODPPS":
            skipped[s] = f"its one host serves both namespaces: checked with the PODPPS entrance of {target.realm}"
        else:
            chosen.append(s)
    if not chosen:
        raise GuardError("route-check: no service to send through this entrance.")
    requested = float(rate if rate is not None else cfg["defaults"]["rate_rps"])
    markers = build_markers(client, chosen, dataset, client.guard.run_tag)
    slot = float(cfg["slot_rps"])
    rates, why = {}, {}
    for s in chosen:
        rates[s], why[s] = service_rate(s, requested)
    slot_list = slots(markers, rates, slot)
    counts = {s: sum(1 for e in slot_list if e.service == s) for s in chosen}
    info = {s: {"rate_rps": counts[s] * slot, "slots": counts[s], "why": why[s]} for s in chosen}
    return Plan(target.realm, target.namespace, routing.entrance_key(target.realm, target.namespace), routing.origin(env),
                dataset, chosen, markers, info, slot_list, duration, client.guard.run_tag, skipped)


# ----------------------------------------------------------------------------- the burst


def send(p: Plan, client: GenericClient, *, run_dir: Path, env: Mapping[str, str], runner: Callable[..., Any] | None = None,
         clock: Callable[[], float] = time.time) -> dict[str, Any]:
    """Verification pass (every marker once), then the k6 burst. Returns the burst record (times, what was sent)."""
    import subprocess

    start = clock()
    verification = []
    sizes: dict[str, int] = {}
    for s in p.services:
        for e in p.markers[s]:
            try:
                res = client.call(e.variants[0], max_chars=200)
            except httpx.HTTPError as exc:  # recorded; the marker is dropped
                verification.append({"key": e.key, "status": None, "ok": False, "detail": type(exc).__name__})
                continue
            verification.append({"key": e.key, "status": res.status, "ok": e.accepts(res.status), "bytes": res.size})
            sizes[e.key] = res.size
    bad = {r["key"] for r in verification if not r["ok"]}
    sending = [e for e in p.slot_list if e.key not in bad]
    if not sending:
        raise GuardError("route-check: no marker answered as expected in the verification pass: nothing was sent.")
    total = len(sending) * float(config()["slot_rps"])
    stage = {"target": total, "duration": p.duration}
    lp = load.LoadPlan(KIND, "route-check-marker", "all", [stage], [[stage]], None, sending, 0.05, None, p.testid,
                       sorted({e.service for e in sending}), start_rps=total, gate_kind="overall")
    k6_start = clock()
    summaries = load.run_k6(lp, sending, client, run_dir=run_dir, env=env, **({"runner": runner} if runner else {}))
    end = clock()
    per_op = (summaries[0].get("per_op") if summaries else None) or {}
    sent: dict[str, dict[str, int]] = {}
    for s in p.services:
        keys = {e.key for e in p.markers[s]}
        verified = [r for r in verification if r["key"] in keys and r.get("status") is not None]
        k6_counts = {k: int((per_op.get(k) or {}).get("count") or 0) for k in keys}
        requests = sum(k6_counts.values()) + len(verified)
        n404 = sum(n for k, n in k6_counts.items() if k.endswith("#404")) + sum(1 for r in verified if r["key"].endswith("#404"))
        nbytes = sum(n * sizes.get(k, 0) for k, n in k6_counts.items()) + sum(r.get("bytes") or 0 for r in verified)
        sent[s] = {"requests": requests, "404": n404, "bytes": nbytes}
    return {"start_epoch": start, "k6_start_epoch": k6_start, "end_epoch": end, "start_utc": _iso(start), "end_utc": _iso(end),
            "duration_s": round(end - k6_start, 1), "total_rps": total, "sent": sent, "verification": verification,
            "dropped_markers": sorted(bad), "k6": summaries}


# ----------------------------------------------------------------------------- the analysis


def window(burst: dict[str, Any]) -> tuple[int, int]:
    """(end T, length L) of the counted window: from before_s before the marker to after_s after it."""
    w = config()["window"]
    t0, t1 = float(burst["start_epoch"]), float(burst["end_epoch"])
    return int(math.ceil(t1 + w["after_s"])), int(math.ceil(t1 - t0 + w["before_s"] + w["after_s"]))


def ready_at(burst: dict[str, Any]) -> float:
    return window(burst)[0] + float(config()["window"]["settle_s"])


def other_bursts(testid: str, root: Path | None = None) -> list[tuple[float, float]]:
    """Counted windows of the other route-check bursts recorded under runs/ (not baselines for this one)."""
    from .report import runs_dir

    root = root or runs_dir()
    out = []
    for path in root.glob(f"*/{KIND}.json") if root.is_dir() else []:
        try:
            data = (json.loads(path.read_text(encoding="utf-8")).get("data") or {})
        except (OSError, ValueError):
            continue
        burst = data.get("burst") or {}
        if data.get("testid") == testid or not burst.get("end_epoch"):
            continue
        end, length = window(burst)
        out.append((end - length, end))
    return out


def _spread(values: list[float]) -> tuple[float, float]:
    med = statistics.median(values)
    mad = statistics.median([abs(v - med) for v in values]) * 1.4826
    return med, max(mad, math.sqrt(max(med, 0.0)), 1.0)


def analyze(data: dict[str, Any], proms: Mapping[str, PromClient | Exception], *, busy: list[tuple[float, float]] | None = None
            ) -> dict[str, Any]:
    """Which candidate deployment received the marker, per service, from the counters of both clusters."""
    cfg = config()
    w, g = cfg["window"], cfg["gates"]
    burst = data["burst"]
    end, length = window(burst)
    tries = int(w["baseline_max_tries"])
    points = [end - k * length for k in range(tries + 1)]  # window ends: points[0] is the counted window
    busy = busy if busy is not None else other_bursts(data.get("testid", ""))
    clean = [p for p in points[1:] if not any(s < p and p - length < e for s, e in busy)][: int(w["baseline_windows"])]
    lo, hi = g["serves_share"]
    services: dict[str, Any] = {}
    for service, sent in burst["sent"].items():
        net = service in cfg["net_services"]
        counters = ["net_tx"] if net else ["requests", "get", "4xx"]
        deployment = catalog.load("observability")["deployments"].get(service, f"{service}-service")
        by_cluster: dict[str, list[str]] = {}
        for cluster, ns in candidates(service):
            by_cluster.setdefault(cluster, []).append(ns)
        rows = []
        for cluster, namespaces in by_cluster.items():
            key = routing.clusters()[cluster]["prometheus"]
            prom = proms.get(key)
            values: dict[str, dict[str, dict[int, float]]] = {c: {} for c in counters}
            error = str(prom) if isinstance(prom, Exception) else (None if prom is not None else "not read")
            for counter in counters if error is None else []:
                q = cfg["counters"][counter].replace("$nss", "|".join(namespaces)).replace("$svc", deployment)
                try:  # raw counter values at every window end and one before the oldest: each window is a difference
                    for series in prom.range(q, points[-1] - length, end, f"{length}s"):  # type: ignore[union-attr]
                        ns = (series.get("metric") or {}).get("namespace")
                        raw = {int(round(float(t))): float(v) for t, v in series.get("values", [])
                               if v not in ("NaN", "+Inf", "-Inf")}
                        values[counter][ns] = {p: raw[p] - raw[p - length] for p in points
                                               if p in raw and p - length in raw and raw[p] >= raw[p - length]}
                except PromError as exc:
                    error = f"{counter}: {exc}"
                    break
            for ns in namespaces:
                row: dict[str, Any] = {"cluster": cluster, "namespace": ns, "prometheus": key}
                if error:
                    row["error"] = error
                    rows.append(row)
                    continue
                for counter in counters:
                    series = values[counter].get(ns) or {}
                    cur = series.get(end)
                    base = [series[p] for p in clean if p in series]
                    if cur is None or not base:
                        row[counter] = {"verdict": "no data", "burst": cur, "baseline": len(base)}
                        continue
                    med, spread = _spread(base)
                    expected = sent["bytes" if counter == "net_tx" else ("404" if counter == "4xx" else "requests")]
                    delta = cur - med
                    moved = delta > 0 and delta >= max(g["noise_k"] * spread, g["moved_min_share"] * expected) and expected > 0
                    row[counter] = {"burst": round(cur, 1), "median": round(med, 1), "spread": round(spread, 1),
                                    "delta": round(delta, 1), "expected": expected,
                                    "share": round(delta / expected, 2) if expected else None,
                                    "verdict": "moved" if moved else "flat"}
                rows.append(row)
        # The marker's own channels: GETs (it sends nothing else) and, when it sent 404s, the 4xx counter (near zero
        # otherwise). A candidate whose requests moved while those stayed flat got someone else's traffic, not the
        # marker (QA202612011745GNXL: evaluation podppss1 +188 requests, +3 GETs, +0 4xx: POSTs of another caller).
        main = "net_tx" if net else "get"

        def moved(r: dict[str, Any], counter: str) -> bool:
            return (r.get(counter) or {}).get("verdict") == "moved"

        movers = [r for r in rows if moved(r, main) and (net or not sent.get("404") or moved(r, "4xx"))]
        others = [r for r in rows if r not in movers and any(moved(r, c) for c in counters)]
        read = [r for r in rows if "error" not in r]
        result: dict[str, Any] = {"sent": sent, "signal": "transmitted bytes (no request counters)" if net else
                                  "Jetty GETs and 4xx (the marker's channels)", "candidates": rows}
        if others:
            result["other_traffic"] = [
                f"{r['cluster']} {r['namespace']}: " + ", ".join(
                    f"{c} {r[c]['delta']:+.0f}" for c in counters if isinstance(r.get(c), dict) and "delta" in r[c])
                + " (not the marker: " + ("its 4xx" if not net and moved(r, main) else "its " + main) + " stayed flat)"
                for r in others]
        if len(movers) == 1:
            r = movers[0]
            share = r[main]["share"]
            if share is not None and lo <= share <= hi:
                result.update(verdict="serves", cluster=r["cluster"], namespace=r["namespace"],
                              text=f"served by {r['cluster']} {r['namespace']} ({share:.2f} of what was sent)")
            else:
                result.update(verdict="unclear", cluster=r["cluster"], namespace=r["namespace"],
                              text=f"{r['cluster']} {r['namespace']} moved by {share} of what was sent")
        elif len(movers) > 1:
            result.update(verdict="split", text="several moved: " + ", ".join(
                f"{r['cluster']} {r['namespace']} {r[main]['share']}" for r in movers))
        elif others:
            result.update(verdict="unclear", text="counters moved, but not the marker's own channels (GETs"
                          + (" and 4xx" if sent.get("404") else "") + ")")
        elif not read:
            result.update(verdict="not read", text="no cluster could be read: " + "; ".join(r.get("error", "") for r in rows))
        else:
            not_read = sorted({r["cluster"] for r in rows if "error" in r})
            result.update(verdict="not seen", text="no candidate received it on the clusters read"
                          + (f" ({', '.join(not_read)} not read)" if not_read else "")
                          + ": the entrance may be served by a cluster the agent does not read")
        services[service] = result
    served = {s: f"{r['cluster']}/{r['namespace']}" for s, r in services.items() if r.get("verdict") == "serves"}
    counted = [s for s in services if s not in cfg["net_services"]]
    places = {served.get(s) for s in counted}
    entrance = next(iter(places)) if len(places) == 1 and None not in places else None
    return {"window_utc": [_iso(end - length), _iso(end)], "window_s": length, "baseline_ends_utc": [_iso(p) for p in clean],
            "services": services, "served": served, "entrance": entrance,
            "conclusive": entrance is not None, "analyzed_utc": _iso(time.time())}


def record_result(data: dict[str, Any], path: Any = None) -> Path | None:
    """catalog/serving.yaml for the origin, entrance and tenant of a conclusive analysis (rtpe_qa.routing.record): the
    measurement holds for the tenant of the account that sent the marker."""
    a = data.get("analysis") or {}
    if not a.get("conclusive"):
        return None
    cluster, ns = a["entrance"].split("/", 1)
    sent = ", ".join(f"{s} {v['requests']}" for s, v in data["burst"]["sent"].items())
    return routing.record({"origin": data["origin"], "entrance": data["entrance"], "cluster": cluster, "namespace": ns,
                           "tenant_id": data.get("tenant_id"), "account": data.get("account"),
                           "verified_utc": data["burst"]["end_utc"], "run": data["testid"],
                           "how": f"rtpe-qa route-check: marker burst {data['burst']['start_utc'][11:19]}-"
                                  f"{data['burst']['end_utc'][11:19]} UTC ({sent} requests), request counters of both clusters",
                           "services": a["served"]}, path)


def format_analysis(data: dict[str, Any]) -> str:
    a = data.get("analysis") or {}
    if not a:
        return "not analyzed yet: rtpe-qa route-check --analyze " + data.get("testid", "<testid>")
    lines = [f"window {a['window_utc'][0][11:19]}..{a['window_utc'][1][11:19]} UTC ({a['window_s']} s) vs the median of "
             f"{len(a['baseline_ends_utc'])} equal windows before it",
             f"{'service':<11} {'candidate':<18} {'sent':>6}  {'requests +':>11} {'GET +':>8} {'4xx +':>8} {'bytes +':>11}  verdict"]
    for service, r in a["services"].items():
        for c in r["candidates"]:
            def cell(counter: str) -> str:
                v = c.get(counter) or {}
                return "-" if "delta" not in v else f"{v['delta']:+.0f}"
            mark = "*" if (r.get("cluster"), r.get("namespace")) == (c["cluster"], c["namespace"]) else " "
            lines.append(f"{service:<11} {mark}{c['cluster'] + ' ' + c['namespace']:<17} {r['sent']['requests']:>6}  "
                         f"{cell('requests'):>11} {cell('get'):>8} {cell('4xx'):>8} {cell('net_tx'):>11}  "
                         + (c.get("error") or (c.get("get") or c.get("requests") or c.get("net_tx") or {}).get("verdict", "")))
        lines.append(f"{'':<11} -> {r['text']}")
        lines += [f"{'':<11}    other traffic, {note}" for note in r.get("other_traffic") or []]
    lines.append(f"entrance {data['entrance']} from {routing.ORIGINS.get(data['origin'], data['origin'])}: "
                 + (f"served by {a['entrance'].replace('/', ' ')}" if a["conclusive"] else "not conclusive (see the rows)"))
    return "\n".join(lines)
