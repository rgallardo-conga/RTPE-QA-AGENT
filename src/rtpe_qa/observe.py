"""Degradation analysis from Prometheus: compare a baseline window with a current window per service and
apply the default gates (p99 <= 1.2x baseline, 5xx <= 0.1 %, CPU throttling <= 5 %, no restarts).

Component isolation: the report ranks services by how much they degraded, so the investigation starts at
the component that changed most, then varies one factor at a time (data size, concurrency, cache).
GET-only against Prometheus (PromClient). The Prometheus read is the one that sees the agent's requests to the realm
(catalog/observability.yaml `serving`, verified by request counters): for qa2 that is the qa1s1 cluster's.

A load run of the agent (`compare --run <testid>`) is compared with the same window a day earlier: the server-side
increase in requests must match what k6 sent, and the server-side latency, 5xx, CPU and throttling are reported next to
the client-side numbers.
"""

from __future__ import annotations

import json
import re
import statistics
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import catalog
from .observability.prometheus import PromClient, PromError

METRICS = ("rps", "p95_s", "p99_s", "r5xx", "cpu_cores", "throttle", "mem_gib", "restarts", "replicas")


@dataclass
class WindowStats:
    avg: float | None
    max: float | None
    last: float | None
    sd: float | None = None


def render(query: str, *, svc: str, ns: str, w: str = "5m") -> str:
    return query.replace("$svc", svc).replace("$ns", ns).replace("$w", w)


def namespace(realm: str, kind: str) -> str:
    try:
        return catalog.load("observability")["namespaces"][realm][kind]
    except KeyError as exc:
        raise PromError(f"No namespace mapping for {realm}/{kind} in catalog/observability.yaml.") from exc


def serving_realm(realm: str, override: str | None = None, namespace_kind: str = "PODPPS", service: str | None = None) -> str:
    """Key of prometheus_endpoints (and of namespaces) whose cluster serves the agent's requests to `realm`
    (rtpe_qa.routing, catalog/serving.yaml); override: another key of prometheus_endpoints."""
    from . import routing

    obs = catalog.load("observability")
    if override:
        if override not in obs["prometheus_endpoints"]:
            raise PromError(f"Unknown Prometheus {override!r}: one of {', '.join(obs['prometheus_endpoints'])}.")
        return override
    return routing.serving(realm, namespace_kind, service).prometheus or realm


def serving_namespace(realm: str, namespace_kind: str, override: str | None = None, service: str | None = None) -> str:
    """The Kubernetes namespace that serves the entrance (realm, namespace kind) on the Prometheus read."""
    from . import routing

    if override:
        return namespace(override, namespace_kind)
    srv = routing.serving(realm, namespace_kind, service)
    return srv.namespace or namespace(serving_realm(realm, None, namespace_kind, service), namespace_kind)


def serving_text(realm: str, prom_realm: str, kind: str, ns: str | None = None) -> str:
    from . import routing

    endpoint = catalog.load("observability")["prometheus_endpoints"][prom_realm]
    where = f"{endpoint['base']}" + (f" (Grafana datasource {endpoint['datasource_uid']})" if endpoint.get("datasource_uid") else "")
    srv = routing.serving(realm, kind)
    why = "" if prom_realm == realm else f": it serves the agent's requests to {realm} {kind} ({srv.basis}, catalog/serving.yaml)"
    return f"server side      : Prometheus {prom_realm} {where}, namespace {ns or namespace(prom_realm, kind)}{why}"


def window_stats(prom: PromClient, query: str, start: float, end: float, step: str = "60s") -> WindowStats:
    series = prom.range(query, start, end, step)
    values = [float(v) for s in series for _, v in s.get("values", []) if v not in ("NaN", "+Inf", "-Inf")]
    if not values:
        return WindowStats(None, None, None)
    return WindowStats(statistics.fmean(values), max(values), values[-1], statistics.pstdev(values) if len(values) > 1 else 0.0)


def collect(prom: PromClient, realm: str, kind: str, services: list[str], start: float, end: float, *, w: str = "5m",
            step: str = "60s", ns: str | None = None) -> dict[str, dict[str, WindowStats]]:
    """realm: key of the namespaces mapping of the Prometheus read (serving_realm); ns: the namespace that serves the
    entrance when it is not the kind's own (catalog/serving.yaml)."""
    obs = catalog.load("observability")
    ns = ns or namespace(realm, kind)
    out: dict[str, dict[str, WindowStats]] = {}
    for service in services:
        svc = obs["deployments"].get(service, f"{service}-service")
        out[service] = {}
        for metric in METRICS:
            try:
                out[service][metric] = window_stats(prom, render(obs["queries"][metric], svc=svc, ns=ns, w=w), start, end, step)
            except PromError as exc:
                out[service][metric] = WindowStats(None, None, None)
                out[service].setdefault("_errors", []).append(f"{metric}: {exc}")  # type: ignore[arg-type]
    return out


def compare(baseline: dict[str, dict[str, WindowStats]], current: dict[str, dict[str, WindowStats]], *,
            latency_gate: bool = True) -> list[dict[str, Any]]:
    """latency_gate=False: no p99 ratio gate (a load window against a quiet one: the latency is compared client-side)."""
    gates = catalog.load("observability")["gates"]
    rows = []
    for service, cur in current.items():
        base = baseline.get(service, {})
        problems = []
        b99, c99 = _avg(base.get("p99_s")), _avg(cur.get("p99_s"))
        ratio = (c99 / b99) if (b99 and c99 is not None) else None
        idle = (_avg(cur.get("rps")) or 0) < gates.get("min_rps_for_latency", 0.05) or (_avg(base.get("rps")) or 0) < gates.get("min_rps_for_latency", 0.05)
        if idle:
            ratio = None  # Dropwizard quantiles keep their last value when there is no traffic: not comparable
        if latency_gate and ratio is not None and ratio > gates["p99_ratio_max"]:
            problems.append(f"p99 {c99 * 1000:.0f} ms = {ratio:.2f}x baseline ({b99 * 1000:.0f} ms)")
        rps, r5 = _avg(cur.get("rps")), _avg(cur.get("r5xx"))
        if rps and r5 is not None and r5 / rps > gates["r5xx_ratio_max"]:
            problems.append(f"5xx {100 * r5 / rps:.2f} % of requests (gate {100 * gates['r5xx_ratio_max']:.1f} %)")
        thr = _max(cur.get("throttle"))
        if thr is not None and thr > gates["throttle_max"]:
            problems.append(f"CPU throttling up to {100 * thr:.1f} % (gate {100 * gates['throttle_max']:.0f} %)")
        rs_b, rs_c = base.get("restarts"), cur.get("restarts")
        if rs_c and rs_c.max is not None and rs_b and rs_b.last is not None and rs_c.max - rs_b.last > gates["restarts_max"]:
            problems.append(f"{rs_c.max - rs_b.last:.0f} container restarts since the baseline")
        rps_b = _avg(base.get("rps"))
        cpu_b, cpu_c = _avg(base.get("cpu_cores")), _avg(cur.get("cpu_cores"))
        p95_c = _avg(cur.get("p95_s"))
        rows.append({
            "service": service,
            "p99_ratio": ratio,
            "baseline_p99_ms": b99 * 1000 if b99 else None,
            "current_p99_ms": c99 * 1000 if c99 is not None else None,
            "current_p95_ms": p95_c * 1000 if p95_c is not None else None,
            "rps_baseline": rps_b,
            "rps_current": rps,
            "rps_delta": (rps - rps_b) if (rps is not None and rps_b is not None) else None,
            "rps_baseline_sd": (base.get("rps") or WindowStats(None, None, None)).sd,
            "r5xx_baseline": _avg(base.get("r5xx")),
            "r5xx_current": r5,
            "cpu_baseline": cpu_b,
            "cpu_current": cpu_c,
            "cpu_delta": (cpu_c - cpu_b) if (cpu_c is not None and cpu_b is not None) else None,
            "throttle_max": thr,
            "restarts_delta": (rs_c.max - rs_b.last) if (rs_c and rs_c.max is not None and rs_b and rs_b.last is not None) else None,
            "replicas": _max(cur.get("replicas")),
            "problems": problems,
            "idle": idle,
            "missing": [m for m in METRICS if (cur.get(m) is None or cur[m].avg is None)],
        })
    rows.sort(key=lambda r: (-(len(r["problems"])), -(r["p99_ratio"] or 0)))
    return rows


def _avg(s: WindowStats | None) -> float | None:
    return s.avg if s else None


def _max(s: WindowStats | None) -> float | None:
    return s.max if s else None


def format_comparison(rows: list[dict[str, Any]], *, baseline: str, current: str) -> str:
    lines = [f"baseline {baseline}  vs  current {current}", "",
             f"{'service':<12}{'p99 base':>10}{'p99 now':>10}{'ratio':>7}{'rps base':>10}{'rps now':>9}{'Δrps':>8}{'5xx/s':>7}"
             f"{'cpu':>7}{'thr max':>8}  verdict"]
    for r in rows:
        f = lambda v, fmt: (fmt % v) if v is not None else "-"  # noqa: E731
        verdict = "DEGRADED: " + "; ".join(r["problems"]) if r["problems"] else ("idle (too little traffic to compare latency)" if r.get("idle") else "ok")
        lines.append(
            f"{r['service']:<12}{f(r['baseline_p99_ms'], '%.0f'):>10}{f(r['current_p99_ms'], '%.0f'):>10}{f(r['p99_ratio'], '%.2f'):>7}"
            f"{f(r['rps_baseline'], '%.1f'):>10}{f(r['rps_current'], '%.1f'):>9}{f(r.get('rps_delta'), '%+.1f'):>8}"
            f"{f(r.get('r5xx_current'), '%.2f'):>7}{f(r.get('cpu_current'), '%.2f'):>7}"
            f"{f((r['throttle_max'] or 0) * 100 if r['throttle_max'] is not None else None, '%.1f%%'):>8}  {verdict}"
        )
        note = (catalog.load("observability").get("metric_notes") or {}).get(r["service"])
        if note:
            lines.append(f"{'':<12}note: {note}")
        elif r["missing"]:
            lines.append(f"{'':<12}no data for: {', '.join(r['missing'])} (check the query/namespace in catalog/observability.yaml)")
    degraded = [r["service"] for r in rows if r["problems"]]
    lines.append("")
    if degraded:
        lines.append(f"Start the isolation at {degraded[0]} (largest change). Next: repeat with one factor changed at a time "
                     "(batch size, concurrency, cache cold/warm) and compare again.")
    else:
        lines.append("No gate broken. If users still see a degradation, compare client-side latency (k6) and the dependencies (cassandra, redis, cache-broker).")
    return "\n".join(lines)


def parse_window(text: str, now: float | None = None) -> tuple[float, float]:
    """'2h' (last 2 h), '26h..24h' (from 26 h ago to 24 h ago), '-26h/-24h', or
    '2026-11-19T10:00/2026-11-19T12:00' (UTC)."""
    from datetime import datetime, timezone

    now = now or time.time()

    def rel(s: str) -> float:
        s = s.strip()
        units = {"m": 60, "h": 3600, "d": 86400}
        if s[-1] in units and s.lstrip("-")[:-1].isdigit():
            return now - abs(int(s.lstrip("-")[:-1])) * units[s[-1]]
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()

    if ".." in text:
        a, b = text.split("..", 1)
        return rel(a), rel(b)
    if "/" in text:
        a, b = text.split("/", 1)
        return rel(a), rel(b)
    return rel(text), now


# ----------------------------------------------------------------------------- a load run against the server side

@dataclass
class RunWindow:
    """One k6 load run of the agent (runs/<testid>/load-*.json): its window and its client-side numbers."""
    testid: str
    kind: str
    service: str
    namespace_kind: str
    start: float
    end: float
    client: dict[str, Any] = field(default_factory=dict)
    serving: dict[str, Any] | None = None  # the serving cluster the run's report recorded (rtpe_qa.routing)


def _seconds(text: str) -> int:
    m = re.fullmatch(r"(\d+)([smhd])", text.strip())
    if not m:
        raise PromError(f"Bad duration {text!r}: use e.g. 24h, 90m.")
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def run_windows(testid: str) -> list[RunWindow]:
    """The live load reports of a run. Window: the k6 run's duration (requests / rate of its segments) ending at the
    report time, which is written right after k6 (before the fixture cleanup); the verification pass is before it."""
    from .report import runs_dir

    folder = runs_dir() / testid
    if not folder.is_dir():
        raise PromError(f"No run folder runs/{testid}.")
    out = []
    for path in sorted(folder.glob("load-*.json")):
        rep = json.loads(path.read_text(encoding="utf-8"))
        data = rep.get("data") if isinstance(rep, dict) else None
        if not rep.get("live") or not isinstance(data, dict) or not data.get("summaries"):
            continue
        sums = data["summaries"]
        requests = sum(int(s.get("requests") or 0) for s in sums)
        duration = sum((s.get("requests") or 0) / s["rps"] for s in sums if s.get("rps"))
        end = datetime.fromisoformat(rep["when_utc"]).timestamp()
        keys = [e.get("key", "") for e in data.get("endpoints") or []]
        service = Counter(k.split(".", 1)[0] for k in keys).most_common(1)[0][0] if keys else data.get("workload", "").split("-")[1]
        unexpected = round(sum((s.get("unexpected_rate") or 0) * (s.get("requests") or 0) for s in sums))
        accepts_5xx = any(re.search(r"\b5(\d\d|xx)\b", str(e.get("accept") or "")) for e in data.get("endpoints") or [])
        counted = [s.get("http_5xx") for s in sums]
        if all(c is not None for c in counted):
            http_5xx, how = sum(counted), "counted by k6"
        elif unexpected == 0 and not accepts_5xx:
            http_5xx, how = 0, "no unexpected answer and no endpoint accepts a 5xx"
        else:
            http_5xx, how = None, f"not counted by this k6 version; {unexpected} unexpected answers"
        client = {"requests": requests, "duration_s": round(duration, 1), "rps": requests / duration if duration else None,
                  "p95_ms": sums[0].get("p95_ms"), "p99_ms": sums[0].get("p99_ms"), "unexpected": unexpected,
                  "http_5xx": http_5xx, "http_5xx_source": how, "endpoints": len(keys), "profile": data.get("profile")}
        out.append(RunWindow(rep.get("testid") or testid, rep.get("kind", path.stem), service,
                             ((rep.get("where") or {}).get("namespace") or "PODPPS").upper(), end - duration, end, client,
                             rep.get("serving") if isinstance(rep.get("serving"), dict) else None))
    if not out:
        raise PromError(f"runs/{testid} holds no live load report.")
    return out


def run_serving(realm: str, window: RunWindow, override: str | None = None) -> tuple[str, str]:
    """(Prometheus key, namespace) to read for a run: --prometheus when given, else the serving cluster its report
    recorded (measured or nominal: the report resolved it for the run's own tenant), else the one catalog/serving.yaml
    gives now for the default tenant."""
    from . import routing

    if override:
        return serving_realm(realm, override), namespace(override, window.namespace_kind)
    rec = window.serving or {}
    cluster = routing.clusters().get(rec.get("cluster") or "") or {}
    if cluster.get("prometheus") and rec.get("namespace"):
        return cluster["prometheus"], rec["namespace"]
    return (serving_realm(realm, None, window.namespace_kind, window.service),
            serving_namespace(realm, window.namespace_kind, None, window.service))


def compare_run(prom: PromClient, prom_realm: str, window: RunWindow, *, shift: str = "24h", w: str = "2m",
                ns: str | None = None) -> dict[str, Any]:
    """The run's window against the same window `shift` earlier (a quiet one), for the run's service: the server-side
    increase in requests must match what k6 sent. Read-only. ns: the namespace that served the run (run_serving)."""
    obs = catalog.load("observability")
    gates = obs["gates"]
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")  # noqa: E731
    shift_s, w_s = _seconds(shift), _seconds(w)
    ns = ns or namespace(prom_realm, window.namespace_kind)
    out: dict[str, Any] = {"testid": window.testid, "kind": "compare-server", "run_kind": window.kind, "service": window.service,
                           "window_utc": [iso(window.start), iso(window.end)],
                           "baseline_utc": [iso(window.start - shift_s), iso(window.end - shift_s)],
                           "prometheus": prom_realm, "namespace": ns,
                           "client": window.client, "server": {}, "problems": []}
    if window.end - window.start < w_s + 60:
        out["verdict"] = f"too short to compare ({window.end - window.start:.0f} s of load)"
        return out
    start = window.start + w_s  # the rate window must lie inside the load
    cur = collect(prom, prom_realm, window.namespace_kind, [window.service], start, window.end, w=w, step="30s", ns=ns)
    base = collect(prom, prom_realm, window.namespace_kind, [window.service], start - shift_s, window.end - shift_s, w=w,
                   step="30s", ns=ns)
    row = compare(base, cur, latency_gate=False)[0]
    out["server"] = {k: row.get(k) for k in ("rps_baseline", "rps_current", "rps_delta", "rps_baseline_sd", "current_p95_ms",
                                             "current_p99_ms", "baseline_p99_ms", "r5xx_baseline", "r5xx_current", "cpu_baseline",
                                             "cpu_current", "cpu_delta", "throttle_max", "restarts_delta", "replicas")}
    if row.get("r5xx_current") is not None:
        out["server"]["r5xx_count"] = round(row["r5xx_current"] * (window.end - start))
    out["problems"] = row["problems"]
    client_rps = window.client.get("rps")
    note = (obs.get("metric_notes") or {}).get(window.service)
    if row.get("rps_current") is None:
        out["verdict"] = "no server-side request metric" + (f" ({note})" if note else "")
    elif row.get("rps_delta") is None:
        out["verdict"] = "no baseline data"
    else:
        noise = max(gates.get("min_rps_for_latency", 0.05), gates.get("run_noise_sd", 2) * (row.get("rps_baseline_sd") or 0))
        out["server"]["noise_rps"] = noise
        lo, hi = gates.get("run_match", [0.75, 1.33])
        ratio = row["rps_delta"] / client_rps if client_rps else None
        out["server"]["added_vs_client"] = ratio
        if client_rps is not None and client_rps < noise:
            out["verdict"] = f"inside the noise (client {client_rps:.2f} rps < {noise:.2f} rps, 2 sd of the baseline rate)"
        elif ratio is not None and lo <= ratio <= hi:
            out["verdict"] = "match"
        else:
            out["verdict"] = f"mismatch (server-side added {row['rps_delta']:.2f} rps vs client {client_rps:.2f} rps)"
    return out


def format_run(result: dict[str, Any]) -> str:
    c, s = result["client"], result.get("server") or {}
    f = lambda v, fmt: (fmt % v) if v is not None else "-"  # noqa: E731
    lines = [f"{result['testid']} {result['run_kind']} {result['service']}: {result['window_utc'][0][11:19]}..{result['window_utc'][1][11:19]} UTC "
             f"vs {result['baseline_utc'][0][:10]} (same window); Prometheus {result['prometheus']}, namespace {result['namespace']}",
             f"  client : {c.get('requests')} requests, {f(c.get('rps'), '%.2f')} rps, p95 {f(c.get('p95_ms'), '%.0f')} ms, "
             f"p99 {f(c.get('p99_ms'), '%.0f')} ms, 5xx {f(c.get('http_5xx'), '%d')} ({c.get('http_5xx_source')})"]
    if s:
        lines.append(f"  server : {f(s.get('rps_current'), '%.2f')} req/s (baseline {f(s.get('rps_baseline'), '%.2f')}, added "
                     f"{f(s.get('rps_delta'), '%+.2f')}), p95 {f(s.get('current_p95_ms'), '%.0f')} ms, p99 {f(s.get('current_p99_ms'), '%.0f')} ms "
                     f"(baseline p99 {f(s.get('baseline_p99_ms'), '%.0f')} ms), 5xx {f(s.get('r5xx_count'), '%d')}, cpu "
                     f"{f(s.get('cpu_current'), '%.2f')} cores ({f(s.get('cpu_delta'), '%+.2f')}), throttling max "
                     f"{f((s.get('throttle_max') or 0) * 100 if s.get('throttle_max') is not None else None, '%.1f%%')}, restarts "
                     f"{f(s.get('restarts_delta'), '%+.0f')}, replicas {f(s.get('replicas'), '%.0f')}")
    lines.append(f"  verdict: {result.get('verdict')}" + (f"; problems: {'; '.join(result['problems'])}" if result.get("problems") else ""))
    return "\n".join(lines)


def write_run(result: dict[str, Any]) -> None:
    """runs/<testid>/compare-server.json|md (the run folder, git-ignored): one entry per load report of the run."""
    from .report import runs_dir

    folder = runs_dir() / result["testid"]
    path = folder / "compare-server.json"
    entries = json.loads(path.read_text(encoding="utf-8")).get("entries", []) if path.is_file() else []
    entries = [e for e in entries if not (e.get("run_kind") == result["run_kind"] and e.get("prometheus") == result["prometheus"])]
    entries.append(result)
    path.write_text(json.dumps({"testid": result["testid"], "kind": "compare-server", "live": False, "entries": entries}, indent=1),
                    encoding="utf-8")
    (folder / "compare-server.md").write_text("# Server-side comparison - " + result["testid"] + "\n\n```\n"
                                              + "\n\n".join(format_run(e) for e in entries) + "\n```\n", encoding="utf-8")


# ----------------------------------------------------------------------------- browser mode (no token)
# One instant query returns every metric for every service of a namespace over a window, so a window costs a
# single GET that can be opened in a browser (Grafana proxy / Prometheus API) and saved as JSON.

_PER_SERVICE = {  # one series per pod (max by pod): some Prometheus scrape every pod twice
    "rps": ("sum", "max by (pod) (rate(io_dropwizard_jetty_MutableServletContextHandler_requests_count{SEL}[5m]))"),
    "p95_s": ("max", "io_dropwizard_jetty_MutableServletContextHandler_requests{SEL,quantile=\"0.95\"}"),
    "p99_s": ("max", "io_dropwizard_jetty_MutableServletContextHandler_requests{SEL,quantile=\"0.99\"}"),
    "r5xx": ("sum", "max by (pod) (rate(io_dropwizard_jetty_MutableServletContextHandler_5xx_responses_total{SEL}[5m]))"),
    "cpu_cores": ("sum", "max by (pod, container) (rate(container_cpu_usage_seconds_total{SEL,container!=\"\",container!=\"POD\"}[5m]))"),
    "mem_gib": ("sum", "max by (pod, container) (container_memory_working_set_bytes{SEL,container!=\"\",container!=\"POD\"}) / 1073741824"),
    "restarts": ("sum", "max by (pod, container) (kube_pod_container_status_restarts_total{SEL})"),
    "replicas": ("count", "count by (pod) (container_memory_working_set_bytes{SEL,container!=\"\",container!=\"POD\"})"),
}
_SVC_RE = "(.*)-[^-]+-[^-]+"


def _by_svc(agg: str, inner: str) -> str:
    return f'{agg} by (svc)(label_replace({inner},"svc","$1","pod","{_SVC_RE}"))'


def combined_queries(realm: str, kind: str, services: list[str], duration_s: int, max_url: int = 3500) -> list[str]:
    """The combined query split in pieces whose URL-encoded length stays under max_url (nginx rejects long URLs)."""
    from urllib.parse import quote

    out: list[str] = []
    current: list[str] = []
    for part in _parts(realm, kind, services, duration_s):
        candidate = current + [part]
        if current and len(quote(" or ".join(candidate))) > max_url:
            out.append(" or ".join(current))
            current = [part]
        else:
            current = candidate
    if current:
        out.append(" or ".join(current))
    return out


def combined_query(realm: str, kind: str, services: list[str], duration_s: int) -> str:
    return " or ".join(_parts(realm, kind, services, duration_s))


def _parts(realm: str, kind: str, services: list[str], duration_s: int) -> list[str]:
    obs = catalog.load("observability")
    ns = namespace(realm, kind)
    deps = "|".join(obs["deployments"].get(s, f"{s}-service") for s in services)
    sel = f'namespace="{ns}",pod=~"({deps})-.*"'
    win = f"{max(60, int(duration_s))}s"
    parts = []
    for metric, (agg, expr) in _PER_SERVICE.items():
        series = _by_svc(agg, expr.replace("{SEL", "{" + sel))
        parts.append(f'label_replace(avg_over_time(({series})[{win}:1m]),"m","{metric}:avg","","")')
        parts.append(f'label_replace(max_over_time(({series})[{win}:1m]),"m","{metric}:max","","")')
    thr = (f'{_by_svc("sum", "max by (pod, container) (rate(container_cpu_cfs_throttled_periods_total{" + sel + "}[5m]))")} / '
           f'{_by_svc("sum", "max by (pod, container) (rate(container_cpu_cfs_periods_total{" + sel + "}[5m]))")}')
    parts.append(f'label_replace(max_over_time(({thr})[{win}:1m]),"m","throttle:max","","")')
    parts.append(f'label_replace(avg_over_time(({thr})[{win}:1m]),"m","throttle:avg","","")')
    return parts


def query_url(realm: str, query: str, at: float) -> str:
    from urllib.parse import quote

    endpoint = catalog.load("observability")["prometheus_endpoints"][realm]
    base = endpoint["base"]
    if endpoint["kind"] == "grafana_proxy":
        base = f"{base}/api/datasources/proxy/uid/{endpoint['datasource_uid']}"
    return f"{base}/api/v1/query?query={quote(query)}&time={int(at)}"


def parse_combined(data: dict[str, Any] | list[dict[str, Any]], services: list[str]) -> dict[str, dict[str, WindowStats]]:
    """data: one saved JSON response, or a list of them (one per piece of combined_queries)."""
    if isinstance(data, list):
        merged = {"data": {"result": [r for d in data for r in ((d.get("data") or {}).get("result") or [])]}}
        data = merged
    obs = catalog.load("observability")
    by_dep = {obs["deployments"].get(s, f"{s}-service"): s for s in services}
    out: dict[str, dict[str, WindowStats]] = {s: {} for s in services}
    raw: dict[tuple[str, str], dict[str, float]] = {}
    for item in (data.get("data") or {}).get("result", []):
        svc = by_dep.get(item["metric"].get("svc", ""))
        metric, _, stat = item["metric"].get("m", "").partition(":")
        if not svc or not metric:
            continue
        try:
            value = float(item["value"][1])
        except (TypeError, ValueError):
            continue
        raw.setdefault((svc, metric), {})[stat] = value
    for (svc, metric), stats in raw.items():
        out[svc][metric] = WindowStats(stats.get("avg"), stats.get("max"), stats.get("max"))
    return out
