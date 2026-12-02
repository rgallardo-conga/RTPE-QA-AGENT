"""The daily pipelines' busy windows on qa2usc and their live traffic (rtpe_qa.quiet): no live load or route-check that
could land on qa2usc inside a window, the pipelines' k6 series and the RTPE traffic before a run, and the in-run abort.
Nothing here reaches a real service or Prometheus."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from rtpe_qa import load, quiet, routing
from rtpe_qa.target import GuardError, resolve_target

EC = "d4b397ad-4a63-4dc7-83f3-af27853ffa53"
MEASURED = {"staging/PODPPS": {"tenants": {EC: {"cluster": "qa2usc", "namespace": "podpps", "run": "QA202612020252OWX2",
                                                "services": {s: "qa2usc/podpps" for s in ("conversion", "dimension")}}}}}


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def test_busy_windows_refuse_a_live_run_that_could_land_on_qa2usc(monkeypatch, busy_windows):
    """User request 2026-12-02: live qa2usc runs stay outside the daily pipelines' windows (weekdays 04:40-13:00 and
    14:00-15:10 UTC; quiet: 13:00-14:00, 15:10-04:40 and weekends)."""
    monkeypatch.setattr(routing, "_entrances", lambda o: MEASURED if o == "local" else {})
    ec = resolve_target("qa2", suite="heavy", service_account="rtpe-ec", env={})
    wed = "2026-12-02T"
    with pytest.raises(GuardError, match="overlaps a busy window of the daily pipelines on qa2usc: Wed 04:40-13:00"):
        quiet.check(ec, ["dimension"], 300, "load", now=_utc(wed + "12:40:00"))
    quiet.check(ec, ["dimension"], 300, "load", now=_utc(wed + "13:00:00"))  # quiet: 13:00-14:00
    with pytest.raises(GuardError, match="14:00-15:10"):
        quiet.check(ec, ["dimension"], 300, "load", now=_utc(wed + "13:57:00"))  # its span reaches into the next window
    quiet.check(ec, ["dimension"], 300, "load", now=_utc(wed + "15:10:00"))
    quiet.check(ec, ["dimension"], 300, "load", now=_utc("2026-12-05T09:00:00"))  # Saturday: no scheduled pipelines
    with pytest.raises(GuardError, match="Thu 04:40-13:00"):
        quiet.check(ec, ["dimension"], 300, "load", now=_utc(wed + "23:59:00").replace(day=3, hour=4, minute=37))
    # Control Developers' qa2 requests land on qa1s1 (measured): qa2usc's windows do not apply; an unmeasured tenant
    # could land on qa2usc (the realm's own cluster): they do
    cd = resolve_target("qa2", suite="load", dataset="dataset1", env={})
    monkeypatch.setattr(routing, "_entrances", lambda o: {"staging/PODPPS": {"tenants": {cd.service_account.tenant_id: {
        "cluster": "qa1s1", "namespace": "podppss1", "run": "QA2026120202579SRR"}}}} if o == "local" else {})
    assert quiet.clusters_for(cd, ["dimension"]) == {"qa1s1"}
    quiet.check(cd, ["dimension"], 300, "load", now=_utc(wed + "12:40:00"))
    assert quiet.clusters_for(ec, ["dimension"]) == {"qa2usc", "qa1s1"}
    assert quiet.next_quiet("qa2usc", 300, now=_utc(wed + "12:40:00")) == _utc(wed + "13:00:00")
    assert quiet.next_quiet("qa2usc", 3600, now=_utc(wed + "13:30:00")) == _utc(wed + "15:10:00")


class FakeProm:
    def __init__(self, pipelines=(), rps=1.0, night=1.0):
        self.pipelines, self.rps, self.night = list(pipelines), rps, night

    def instant(self, query, at=None):
        if "k6_data_sent_total" in query:
            return [{"metric": p, "value": [at, "1"]} for p in self.pipelines]
        return [{"metric": {}, "value": [at, str(self.rps if "requests_count" in query else 0.2)]}]

    def range(self, query, start, end, step):
        return [{"metric": {}, "values": [[start + 120 * i, str(self.night if "requests_count" in query else 0.2)]
                                         for i in range(10)]}]


def test_the_live_check_reads_the_pipelines_k6_series_and_the_rtpe_traffic(busy_windows):
    at = _utc("2026-12-02T13:05:00").timestamp()
    quiet_now = quiet.check_live(FakeProm(), seconds=300, now=at)
    assert quiet_now.quiet and "QUIET" in quiet_now.text()
    running = quiet.check_live(FakeProm(pipelines=[{"pipeline": "qa-lookup-perf-test", "load_level": "low"}]), now=at)
    assert not running.quiet and "qa-lookup-perf-test" in running.text()
    loud = quiet.check_live(FakeProm(rps=40.0, night=2.0), now=at)
    assert not loud.quiet and "above 11.0 (quiet night 2.0)" in loud.text()
    assert quiet.check_live(FakeProm(rps=40.0, night=2.0), now=at, own_rps={s: 35.0 for s in quiet.config()["traffic"]["services"]}).quiet
    in_window = quiet.check_live(FakeProm(), seconds=300, now=_utc("2026-12-02T12:30:00").timestamp())
    assert not in_window.quiet and in_window.windows


def test_a_load_is_aborted_and_inconclusive_when_a_pipeline_starts(tmp_path):
    """Coordinator 2026-12-02: if pipeline traffic starts during a run, abort it, mark it inconclusive, do not retry."""
    class Proc:
        def __init__(self):
            self.polls, self.returncode, self.terminated = 0, None, False

        def poll(self):
            self.polls += 1
            return self.returncode

        def terminate(self):
            self.terminated, self.returncode = True, 1

        def wait(self, timeout=None):
            return self.returncode

    proc = Proc()
    calls = iter([None, "pipeline traffic started on qa2usc: qa-lookup-perf-test"])
    ticks = iter(range(0, 10_000, 30))
    out = load._run_watched(["k6"], {}, str(tmp_path), lambda: next(calls), 60, popen=lambda *a, **k: proc,
                            clock=lambda: float(next(ticks)), sleep=lambda s: None)
    assert proc.terminated and out.aborted.startswith("pipeline traffic started") and out.returncode == 1
    plan = SimpleNamespace(segments=[[{"target": 1, "duration": "1m"}]], segment_starts=lambda: [1], testid="T",
                           profile="short", workload="w", error_rate=0.01, p99_ms=None)
    client = SimpleNamespace(tokens=SimpleNamespace(token=lambda s: "tok"), target=SimpleNamespace(realm="staging"))
    ep = SimpleNamespace(service="lookup", to_k6=lambda: {})
    summaries = load.run_k6(plan, [ep], client, run_dir=tmp_path, env={}, watch=lambda: "pipeline traffic started",
                            watch_s=0, popen=lambda *a, **k: Proc())
    (s,) = summaries
    assert s["aborted"] == "pipeline traffic started" and s["problems"] == ["inconclusive: aborted (pipeline traffic started)"]
    assert s["per_op"] == {}  # no verdict comes from an aborted run
