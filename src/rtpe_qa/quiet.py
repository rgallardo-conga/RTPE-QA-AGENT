"""Busy windows of the daily ADO pipelines on qa2usc, and their live traffic (catalog/load-reads.yaml `window`).

Coordinator instruction 2026-12-02, for the user's request to validate qa2usc "fuera de las ventanas de las pipelines
diarias":
- busy windows (`busy_utc`, per cluster): a live load or route-check that could land on a cluster with busy windows is
  refused when its span [now, now + duration] overlaps one (rtpe-qa load, route-check and the planner's live loads);
- live traffic, before every live run on qa2usc (`rtpe-qa quiet-check`): the pipelines' own k6 metrics (the daily
  pipelines remote-write them to PrometheusAKSQA2 with a `pipeline` label; the agent's k6 never writes there) and the
  RTPE services' request rate and CPU against the last quiet night;
- during a load on qa2usc: the pipeline signal is polled (`watch_s`) and the load is aborted and marked inconclusive when
  a pipeline's k6 series appears. Only Prometheus reads (PrometheusAKSQA2); nothing is sent to the services.
"""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from . import catalog, routing
from .target import GuardError, Target

DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DECISION = "user request 2026-12-02: live qa2usc runs stay outside the daily pipelines' windows (coordinator instruction)"


def config() -> dict[str, Any]:
    return dict(catalog.load("load-reads").get("window") or {})


def _days(text: str) -> set[int]:
    out: set[int] = set()
    for part in str(text).split(","):
        part = part.strip()
        if "-" in part:
            a, b = (DAYS.index(x.strip()) for x in part.split("-", 1))
            out.update(range(a, b + 1) if a <= b else [*range(a, 7), *range(0, b + 1)])
        elif part:
            out.add(DAYS.index(part))
    return out


def _minutes(hhmm: str) -> int:
    h, m = str(hhmm).split(":")
    return int(h) * 60 + int(m)


@dataclass(frozen=True)
class Window:
    cluster: str
    days: frozenset[int]
    start_min: int
    end_min: int
    what: str

    def text(self) -> str:
        days = ",".join(DAYS[d] for d in sorted(self.days))
        return (f"{days} {self.start_min // 60:02d}:{self.start_min % 60:02d}-{self.end_min // 60:02d}:{self.end_min % 60:02d} "
                f"UTC on {self.cluster} ({' '.join(self.what.split())})")


def windows(cluster: str | None = None) -> list[Window]:
    out = []
    for w in config().get("busy_utc") or []:
        win = Window(w["cluster"], frozenset(_days(w["days"])), _minutes(w["from"]), _minutes(w["to"]), str(w.get("what", "")))
        if cluster in (None, win.cluster):
            out.append(win)
    return out


def overlapping(start: datetime, seconds: float, cluster: str) -> list[tuple[Window, datetime, datetime]]:
    """The busy windows of `cluster` that overlap [start, start + seconds] (UTC), with their dated span."""
    start = start.astimezone(timezone.utc)
    end = start + timedelta(seconds=max(0.0, seconds))
    found = []
    day = (start - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= end:
        for w in windows(cluster):
            if day.weekday() not in w.days:
                continue
            w0, w1 = day + timedelta(minutes=w.start_min), day + timedelta(minutes=w.end_min)
            if w0 < end and start < w1:
                found.append((w, w0, w1))
        day += timedelta(days=1)
    return found


def clusters_for(target: Target, services: Iterable[str]) -> set[str]:
    """Every cluster a run of `target` against `services` could land on: the serving cluster of each service for the
    account's tenant and environment and, when that is not measured, the clusters measured for other tenants."""
    out: set[str] = set()
    sa = target.service_account
    for service in services:
        srv = routing.serving(target.realm, target.namespace, service, tenant=sa.tenant_id, environment=sa.environment_id)
        if srv.cluster:
            out.add(srv.cluster)
        if not srv.measured:
            out.update(o.split("/", 1)[0] for o in srv.others)
    return out


def check(target: Target, services: Iterable[str], seconds: float, what: str, *, now: datetime | None = None) -> None:
    """Raise unless the run's span stays outside every busy window of the clusters it could land on."""
    now = now or datetime.now(timezone.utc)
    hits = [(c, w, w0, w1) for c in sorted(clusters_for(target, services)) for w, w0, w1 in overlapping(now, seconds, c)]
    if hits:
        c, w, w0, w1 = hits[0]
        raise GuardError(
            f"{what}: its span {now:%H:%M}-{now + timedelta(seconds=seconds):%H:%M} UTC overlaps a busy window of the daily "
            f"pipelines on {c}: {w0:%a %H:%M}-{w1:%H:%M} UTC ({' '.join(w.what.split())}). {DECISION}; catalog/load-reads.yaml "
            f"window.busy_utc. Run it in a quiet period ({config().get('proposal', '')}).")


def next_quiet(cluster: str, seconds: float, *, now: datetime | None = None) -> datetime:
    """The first start, from now, whose span [start, start + seconds] overlaps no busy window of `cluster`."""
    t = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    for _ in range(7 * 24 * 12):
        hits = overlapping(t, seconds, cluster)
        if not hits:
            return t
        t = max(w1 for _, _, w1 in hits)
    return t


# ----------------------------------------------------------------------------- live traffic (Prometheus reads)


def pipeline_prometheus(cluster: str = "qa2usc") -> str:
    return routing.clusters()[cluster]["prometheus"]


def active_pipelines(prom: Any, *, at: float | None = None, lookback: str = "3m") -> list[dict[str, str]]:
    """The daily pipelines whose k6 series have samples in the last `lookback` (their remote-written k6 metrics)."""
    query = str(config().get("pipeline_signal") or "").replace("$w", lookback)
    return [dict(s.get("metric") or {}) for s in prom.instant(query, at) if s.get("metric") is not None]


def _ref_span(now: float) -> tuple[float, float]:
    a, b = (config().get("traffic") or {}).get("reference_utc") or ["02:00", "04:00"]
    day = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start, end = day + timedelta(minutes=_minutes(a)), day + timedelta(minutes=_minutes(b))
    if end.timestamp() > now:
        start, end = start - timedelta(days=1), end - timedelta(days=1)
    return start.timestamp(), end.timestamp()


@dataclass
class Traffic:
    service: str
    rps_now: float | None
    rps_ref: float | None
    cpu_now: float | None
    cpu_ref: float | None
    busy: list[str] = field(default_factory=list)


def _total(prom: Any, query: str, at: float) -> float | None:
    vals = [float(s["value"][1]) for s in prom.instant(query, at) if s.get("value") and s["value"][1] not in ("NaN", "+Inf", "-Inf")]
    return sum(vals) if vals else None


def _median(prom: Any, query: str, start: float, end: float) -> float | None:
    per_t: dict[float, float] = {}
    for s in prom.range(query, start, end, "120s"):
        for t, v in s.get("values", []):
            if v not in ("NaN", "+Inf", "-Inf"):
                per_t[float(t)] = per_t.get(float(t), 0.0) + float(v)
    return statistics.median(per_t.values()) if per_t else None


def traffic(prom: Any, *, at: float | None = None, cluster: str = "qa2usc", own_rps: dict[str, float] | None = None
            ) -> list[Traffic]:
    """Request rate (both RTPE namespaces) and CPU per service now vs the median of the last quiet night. own_rps: the
    agent's own client rate per service (subtracted from the current rate)."""
    obs = catalog.load("observability")
    cfg = config().get("traffic") or {}
    gate = cfg.get("busy_if") or {}
    at = at or time.time()
    r0, r1 = _ref_span(at)
    namespaces = "|".join((routing.clusters()[cluster].get("namespaces") or {}).values())
    out = []
    for service in cfg.get("services") or []:
        svc = obs["deployments"].get(service, f"{service}-service")
        rps_q = obs["queries"]["rps"].replace('namespace="$ns"', f'namespace=~"{namespaces}"').replace("$svc", svc).replace("$w", "3m")
        cpu_q = obs["queries"]["cpu_cores"].replace('namespace="$ns"', f'namespace=~"{namespaces}"').replace("$svc", svc).replace("$w", "3m")
        rps_now, cpu_now = _total(prom, rps_q, at), _total(prom, cpu_q, at)
        rps_ref, cpu_ref = _median(prom, rps_q, r0, r1), _median(prom, cpu_q, r0, r1)
        row = Traffic(service, rps_now, rps_ref, cpu_now, cpu_ref)
        mine = (own_rps or {}).get(service, 0.0)
        if rps_now is not None and rps_ref is not None:
            limit = rps_ref * float(gate.get("rps_factor", 3)) + float(gate.get("rps_margin", 5))
            if rps_now - mine > limit:
                row.busy.append(f"{rps_now - mine:.1f} rps above {limit:.1f} (quiet night {rps_ref:.1f})")
        if cpu_now is not None and cpu_ref is not None and not mine:
            limit = cpu_ref * float(gate.get("cpu_factor", 2)) + float(gate.get("cpu_margin_cores", 1))
            if cpu_now > limit:
                row.busy.append(f"CPU {cpu_now:.2f} cores above {limit:.2f} (quiet night {cpu_ref:.2f})")
        out.append(row)
    return out


@dataclass
class QuietResult:
    when_utc: str
    windows: list[str]
    pipelines: list[dict[str, str]]
    traffic: list[Traffic]
    error: str | None = None

    @property
    def quiet(self) -> bool:
        return self.error is None and not self.windows and not self.pipelines and not any(t.busy for t in self.traffic)

    def text(self) -> str:
        lines = [f"quiet check      : {self.when_utc} UTC, {'QUIET' if self.quiet else 'BUSY: wait'}"]
        lines += [f"  busy window    : {w}" for w in self.windows]
        lines += [f"  pipeline k6    : {p.get('pipeline', '?')} ({p.get('load_level', '-')})" for p in self.pipelines]
        if self.error:
            lines.append(f"  not readable   : {self.error}")
        for t in self.traffic:
            def f(v: float | None, unit: str) -> str:
                return "-" if v is None else f"{v:.2f}{unit}"
            lines.append(f"  {t.service:<11} rps {f(t.rps_now, ''):>7} (night {f(t.rps_ref, ''):>6})  CPU {f(t.cpu_now, ' c'):>8} "
                         f"(night {f(t.cpu_ref, ' c'):>8})" + (f"  BUSY: {'; '.join(t.busy)}" if t.busy else ""))
        return "\n".join(lines)


def check_live(prom: Any, *, seconds: float = 0.0, cluster: str = "qa2usc", now: float | None = None,
               own_rps: dict[str, float] | None = None) -> QuietResult:
    """Windows, pipeline k6 series and RTPE traffic on `cluster` (read-only)."""
    now = now or time.time()
    dt = datetime.fromtimestamp(now, timezone.utc)
    wins = [f"{w0:%H:%M}-{w1:%H:%M} UTC ({' '.join(w.what.split())})" for w, w0, w1 in overlapping(dt, seconds, cluster)]
    try:
        pipes = active_pipelines(prom, at=now)
        rows = traffic(prom, at=now, cluster=cluster, own_rps=own_rps)
        return QuietResult(dt.isoformat(timespec="seconds")[:19], wins, pipes, rows)
    except Exception as exc:  # noqa: BLE001 - not readable: the check does not pass
        return QuietResult(dt.isoformat(timespec="seconds")[:19], wins, [], [], f"{type(exc).__name__}: {exc}"[:300])


def watcher(prom: Any, *, lookback: str = "2m") -> Callable[[], str | None]:
    """During a load: a reason to abort when a daily pipeline's k6 series appears (its own signal, independent of the
    agent's traffic), else None. A read that fails does not abort the run (it is reported by the after-run comparison)."""
    def watch() -> str | None:
        try:
            pipes = active_pipelines(prom, lookback=lookback)
        except Exception:  # noqa: BLE001
            return None
        if pipes:
            return "pipeline traffic started on qa2usc: " + ", ".join(p.get("pipeline", "?") for p in pipes)
        return None
    return watch
