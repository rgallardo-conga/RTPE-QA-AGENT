"""Degradation analysis from Prometheus: compare a baseline window with a current window per service and
apply the default gates (p99 <= 1.2x baseline, 5xx <= 0.1 %, CPU throttling <= 5 %, no restarts).

Component isolation: the report ranks services by how much they degraded, so the investigation starts at
the component that changed most, then varies one factor at a time (data size, concurrency, cache).
GET-only against Prometheus (PromClient).
"""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass
from typing import Any

from . import catalog
from .observability.prometheus import PromClient, PromError

METRICS = ("rps", "p95_s", "p99_s", "r5xx", "cpu_cores", "throttle", "mem_gib", "restarts", "replicas")


@dataclass
class WindowStats:
    avg: float | None
    max: float | None
    last: float | None


def render(query: str, *, svc: str, ns: str, w: str = "5m") -> str:
    return query.replace("$svc", svc).replace("$ns", ns).replace("$w", w)


def namespace(realm: str, kind: str) -> str:
    try:
        return catalog.load("observability")["namespaces"][realm][kind]
    except KeyError as exc:
        raise PromError(f"No namespace mapping for {realm}/{kind} in catalog/observability.yaml.") from exc


def window_stats(prom: PromClient, query: str, start: float, end: float, step: str = "60s") -> WindowStats:
    series = prom.range(query, start, end, step)
    values = [float(v) for s in series for _, v in s.get("values", []) if v not in ("NaN", "+Inf", "-Inf")]
    if not values:
        return WindowStats(None, None, None)
    return WindowStats(statistics.fmean(values), max(values), values[-1])


def collect(prom: PromClient, realm: str, kind: str, services: list[str], start: float, end: float) -> dict[str, dict[str, WindowStats]]:
    obs = catalog.load("observability")
    ns = namespace(realm, kind)
    out: dict[str, dict[str, WindowStats]] = {}
    for service in services:
        svc = obs["deployments"].get(service, f"{service}-service")
        out[service] = {}
        for metric in METRICS:
            try:
                out[service][metric] = window_stats(prom, render(obs["queries"][metric], svc=svc, ns=ns), start, end)
            except PromError as exc:
                out[service][metric] = WindowStats(None, None, None)
                out[service].setdefault("_errors", []).append(f"{metric}: {exc}")  # type: ignore[arg-type]
    return out


def compare(baseline: dict[str, dict[str, WindowStats]], current: dict[str, dict[str, WindowStats]]) -> list[dict[str, Any]]:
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
        if ratio is not None and ratio > gates["p99_ratio_max"]:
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
        rows.append({
            "service": service,
            "p99_ratio": ratio,
            "baseline_p99_ms": b99 * 1000 if b99 else None,
            "current_p99_ms": c99 * 1000 if c99 is not None else None,
            "rps_baseline": _avg(base.get("rps")),
            "rps_current": rps,
            "cpu_current": _avg(cur.get("cpu_cores")),
            "throttle_max": thr,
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
             f"{'service':<12}{'p99 base':>10}{'p99 now':>10}{'ratio':>7}{'rps base':>10}{'rps now':>9}{'cpu':>7}{'thr max':>8}  verdict"]
    for r in rows:
        f = lambda v, fmt: (fmt % v) if v is not None else "-"  # noqa: E731
        verdict = "DEGRADED: " + "; ".join(r["problems"]) if r["problems"] else ("idle (too little traffic to compare latency)" if r.get("idle") else "ok")
        lines.append(
            f"{r['service']:<12}{f(r['baseline_p99_ms'], '%.0f'):>10}{f(r['current_p99_ms'], '%.0f'):>10}{f(r['p99_ratio'], '%.2f'):>7}"
            f"{f(r['rps_baseline'], '%.1f'):>10}{f(r['rps_current'], '%.1f'):>9}{f(r['cpu_current'], '%.2f'):>7}"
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


# ----------------------------------------------------------------------------- browser mode (no token)
# One instant query returns every metric for every service of a namespace over a window, so a window costs a
# single GET that can be opened in a browser (Grafana proxy / Prometheus API) and saved as JSON.

_PER_SERVICE = {
    "rps": ("sum", "rate(io_dropwizard_jetty_MutableServletContextHandler_requests_count{SEL}[5m])"),
    "p95_s": ("max", "io_dropwizard_jetty_MutableServletContextHandler_requests{SEL,quantile=\"0.95\"}"),
    "p99_s": ("max", "io_dropwizard_jetty_MutableServletContextHandler_requests{SEL,quantile=\"0.99\"}"),
    "r5xx": ("sum", "rate(io_dropwizard_jetty_MutableServletContextHandler_5xx_responses_total{SEL}[5m])"),
    "cpu_cores": ("sum", "rate(container_cpu_usage_seconds_total{SEL,container!=\"\",container!=\"POD\"}[5m])"),
    "mem_gib": ("sum", "container_memory_working_set_bytes{SEL,container!=\"\",container!=\"POD\"} / 1073741824"),
    "restarts": ("sum", "kube_pod_container_status_restarts_total{SEL}"),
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
    thr = (f'{_by_svc("sum", "rate(container_cpu_cfs_throttled_periods_total{" + sel + "}[5m])")} / '
           f'{_by_svc("sum", "rate(container_cpu_cfs_periods_total{" + sel + "}[5m])")}')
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
