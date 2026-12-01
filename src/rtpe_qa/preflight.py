"""Noise control before a measurement: network probes and a control workload.

- Network: N timed GETs to the login host and to each service host (a cheap read), coefficient of variation.
- Control: the same cheap read repeated M times; if its latency varies too much (CoV above the threshold) or
  any call fails, the run is marked INCONCLUSIVE and should be repeated later.
- Every series starts with one unmeasured warm-up request: the first request of a series may open a new connection
  (QA2026120118194E7V: 550-850 ms through qa1s1's edge, then about 110 ms), which is not noise.
Read-only.
"""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass

import httpx

from .generic import GenericClient

CONTROL = ("evaluation", "ping", {})
PROBES = {
    "dimension": ("getDimensionMetadata_1", {"dimName": "DIM1"}),
    "lookup": ("getTableMetadataByName", {"table-name": "LOOKUP1"}),
    "evaluation": ("ping", {}),
    "conversion": ("currencyList", {}),
    "uom": ("GetUomCategory", {}),
    "prontoui": ("getMenus", {}),
}


@dataclass
class ProbeStats:
    name: str
    samples: list[float]
    failures: int

    @property
    def p50(self) -> float | None:
        return statistics.median(self.samples) if self.samples else None

    @property
    def cov(self) -> float | None:
        if len(self.samples) < 2:
            return None
        mean = statistics.fmean(self.samples)
        return statistics.pstdev(self.samples) / mean if mean else None


def _time(fn) -> float | None:
    started = time.perf_counter()
    try:
        fn()
    except httpx.HTTPError:
        return None
    return (time.perf_counter() - started) * 1000


def _warm(fn) -> None:
    """One unmeasured request (connection setup); its errors are left to the measured ones."""
    try:
        fn()
    except httpx.HTTPError:
        pass


def run(client: GenericClient, *, samples: int = 5, control_samples: int = 20, cov_max: float = 0.5,
        datasets: bool = True) -> tuple[str, list[ProbeStats]]:
    stats: list[ProbeStats] = []
    login = client.target.auth_url
    s = ProbeStats("login host", [], 0)
    _warm(lambda: client.http.request("GET", f"{login}/"))
    for _ in range(samples):
        t = _time(lambda: client.http.request("GET", f"{login}/"))
        if t is None:
            s.failures += 1
        else:
            s.samples.append(t)
    stats.append(s)
    for service, (op, path) in PROBES.items():
        if path and not datasets:
            continue
        planned = client.plan(service, op, path=path)
        s = ProbeStats(f"{service} {op}", [], 0)
        _warm(lambda: client.call(planned, max_chars=100))
        for _ in range(samples):
            try:
                res = client.call(planned, max_chars=100)
            except httpx.HTTPError:
                s.failures += 1
                continue
            if res.status >= 500:
                s.failures += 1
            s.samples.append(res.elapsed_ms)
        stats.append(s)
    planned = client.plan(*CONTROL[:2], path=CONTROL[2])
    control = ProbeStats("control (evaluation ping)", [], 0)
    _warm(lambda: client.call(planned, max_chars=100))
    for _ in range(control_samples):
        try:
            res = client.call(planned, max_chars=100)
            control.samples.append(res.elapsed_ms)
            if res.status != 200:
                control.failures += 1
        except httpx.HTTPError:
            control.failures += 1
    stats.append(control)
    cov = control.cov
    if control.failures or cov is None or cov > cov_max:
        verdict = "INCONCLUSIVE"
    else:
        verdict = "OK"
    return verdict, stats


def summarize(verdict: str, stats: list[ProbeStats], cov_max: float = 0.5) -> str:
    lines = [f"{'probe':<36}{'n':>4}{'fail':>6}{'p50 ms':>9}{'CoV':>7}"]
    for s in stats:
        lines.append(f"{s.name:<36}{len(s.samples):>4}{s.failures:>6}{(s.p50 or 0):>9.0f}{(s.cov or 0):>7.2f}")
    lines.append("")
    lines.append(f"Noise: {verdict} (control CoV must be <= {cov_max} with no failures)."
                 + (" Repeat later or find what is busy before trusting a measurement." if verdict != "OK" else ""))
    return "\n".join(lines)
