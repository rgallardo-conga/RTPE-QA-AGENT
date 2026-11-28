"""Read load for every eligible read endpoint (rtpe_qa.readload, rtpe_qa.load). No network, no k6 process."""

import json
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rtpe_qa import cli, coverage, load, longrun, openapi, planner, policy, readload, verified
from rtpe_qa.auth import TokenProvider
from rtpe_qa.generic import GenericClient
from rtpe_qa.http import Http
from rtpe_qa.protected import DataGuard
from rtpe_qa.target import GuardError, resolve_target

TAG = "QA202611281200LOAD"
TOKEN = "t" * 40
KNOWN_CD = {"lookup.getAllIdAndNames", "prontoui.getLookups"}  # lookup-list-500-control-developers


@pytest.fixture()
def key_path(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "privatekey.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(path)


def _dry_client(account=None, suite="load", dataset="dataset1"):
    target = resolve_target("qa2", suite=suite, service_account=account, dataset=dataset, env={})
    http = Http(dry_run=True)
    return GenericClient(target, http, TokenProvider(target, http, dry_run=True), guard=DataGuard(TAG))


def test_every_eligible_read_endpoint_has_a_read_workload_and_nothing_else_does():
    """User 2026-11-28: load, performance and soak/spike/stress for every eligible read endpoint (GETs and the
    allowlisted read-only POSTs). Only known failures of the tenant stay out."""
    for service in readload.model()["services"]:
        reads = {o.key for o in readload.eligible_reads(service)}
        cd = readload.static_ops(f"reads-{service}-dataset1")
        cp = readload.static_ops(f"reads-{service}-companyp-default")
        assert reads - cd == {k for k in KNOWN_CD if k.startswith(service + ".")}, service
        assert reads == cp, service
        for key in cd | cp:
            op = openapi.find(*key.split(".", 1))
            assert openapi.classify(op) == "read" and not policy.exclusion(op), key


def test_read_workload_plan_reads_only_negative_paths_and_budget_ramp():
    client = _dry_client()
    plan = load.plan_load(client, "stepped", workload="reads-evaluation-dataset1", rate=None, base=None, duration=None, testid=TAG)
    assert all(v.kind == "read" for e in plan.targets for v in e.variants) and plan.endpoint_count == 30
    by_key = {e.key: e for e in plan.targets}
    assert by_key["evaluation.get"].source == "negative" and by_key["evaluation.get"].accepts(404) and not by_key["evaluation.get"].accepts(200)
    assert by_key["evaluation.get"].variants[0].url.endswith(f"/configure/credential/name/{TAG}_NO_CREDENTIAL")
    values = by_key["evaluation.getValues"]
    assert len(values.variants) == 20 and {v.url.split("/")[-3] for v in values.variants} == {"PM1", "PM2", "PM3", "PM4", "PM5"}
    assert len(values.variants[0].body["batchItems"]) == 10
    assert by_key["evaluation.get_1"].accepts(404)  # catalog/sweep.yaml expect: iteration limits not configured
    # p95 start 29 rps, x1.5 per step up to the 106.3 rps ceiling; one k6 run per step, gated before the next
    assert sorted({s["target"] for s in plan.stages}) == [29.0, 43.5, 65.2, 97.9, 106.3] and len(plan.segments) == 5
    assert plan.gate_kind == "step" and plan.segment_starts()[1] == 29.0
    lookup = load.plan_load(client, "baseline", workload="reads-lookup-dataset1", rate=None, base=None, duration=None, testid=TAG)
    assert ("lookup.getAllIdAndNames" in dict(lookup.excluded)) and "known failure" in dict(lookup.excluded)["lookup.getAllIdAndNames"]
    assert load.peak(lookup.stages) == round(0.2 * lookup.endpoint_count, 1)  # performance: 0.2 rps per endpoint
    spike = load.plan_load(client, "spike", workload="reads-evaluation-dataset1", rate=None, base=None, duration=None, testid=TAG)
    assert spike.start_rps == 29.0 and spike.stages[0]["target"] == 29.0 and load.peak(spike.stages) == 106.3  # steady base, then the ceiling
    with pytest.raises(GuardError, match="budget"):
        load.plan_load(client, "load", workload="reads-lookup-dataset1", rate=500, base=None, duration=None, testid=TAG)


def test_k6_gets_whole_requests_per_minute_and_never_a_token():
    client = _dry_client()
    plan = load.plan_load(client, "stepped", workload="reads-conversion-dataset1", rate=None, base=None, duration=None, testid=TAG)
    cmd = load.k6_command(plan, targets_file=readload.catalog.root() / "runs" / TAG / "t.json",
                          summary_file=readload.catalog.root() / "runs" / TAG / "s.json", segment=plan.segments[1], realm="staging",
                          start_rps=plan.segment_starts()[1])
    stages = json.loads(next(c for c in cmd if c.startswith("STAGES="))[len("STAGES="):])
    assert all(isinstance(s["target"], int) for s in stages) and stages[0]["target"] == 90  # 1.5 rps
    assert "START_RATE=60" in cmd and "TIME_UNIT=1m" in cmd and "--no-usage-report" in cmd
    assert not any(TOKEN in c or "Bearer" in c for c in cmd)
    assert load.requests([{"target": 1, "duration": "1m"}], start=1) == 60


def _mock_client(key_path, handler, account=None, dataset="dataset1", suite="load", realm="qa2"):
    target = resolve_target(realm, suite=suite, service_account=account, dataset=dataset, env={})

    def wrapped(request):
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        return handler(request)

    http = Http(dry_run=False, transport=httpx.MockTransport(wrapped))
    return GenericClient(target, http, TokenProvider(target, http, dry_run=False, key_path=key_path), guard=DataGuard(TAG))


def _dimension_service(log):
    def handler(request):
        method, path = request.method, request.url.path
        log.append(f"{method} {path}")
        body = json.loads(request.content) if request.content and request.headers.get("content-type", "").startswith("application/json") else None
        if method == "POST" and path == "/api/dimensions":
            return httpx.Response(201, json={"id": "dim-1", "name": body["name"]})
        if method == "POST" and path.endswith("/aspects"):
            return httpx.Response(201, json={"id": f"asp-{body['name']}", "name": body["name"]})
        if method == "POST" and path.endswith("/nodes/batch"):
            return httpx.Response(200, json={})
        if method == "POST" and path.endswith("/node-attributes"):
            return httpx.Response(201, json={})
        if method == "PUT":
            return httpx.Response(204)
        if method == "DELETE":
            return httpx.Response(204)
        if path.endswith("/node-attributes/name/A1"):
            return httpx.Response(200, json={"id": "attr-1", "name": "A1"})
        if "/nodes/name/" in path:
            return httpx.Response(200, json={"id": f"node-{path.rsplit('/', 1)[-1]}", "name": path.rsplit("/", 1)[-1]})
        return httpx.Response(200, json={})
    return handler


def _fake_k6(calls, outcomes=None, log=None):
    """Stands in for subprocess.run: writes the summary k6 would export and records the call."""
    def runner(cmd, env, cwd):
        i = len(calls)
        calls.append({"cmd": cmd, "env": env, "cwd": cwd})
        if log is not None:
            log.append("K6 RUN")
        outcome = (outcomes or [{}])[min(i, len(outcomes or [{}]) - 1)]
        targets = json.loads(open(next(c for c in cmd if c.startswith("TARGETS_FILE="))[len("TARGETS_FILE="):], encoding="utf-8").read())
        metrics = {"http_reqs": {"count": 3000, "rate": 10}, "http_req_duration": {"p(95)": 90, "p(99)": outcome.get("p99", 100), "max": 300},
                   "http_req_failed": {"value": 0}, "rtpe_ok": {"value": 1 - outcome.get("unexpected", 0)}, "dropped_iterations": {"count": 0}}
        for t in targets:
            metrics[f"rtpe_op_{t['metric']}_ms"] = {"count": 60, "p(95)": 80, "p(99)": outcome.get("p99", 100), "max": 200}
            metrics[f"rtpe_op_{t['metric']}_ok"] = {"value": 1}
        summary = next(cmd[i + 1] for i, c in enumerate(cmd) if c == "--summary-export")
        with open(summary, "w", encoding="utf-8") as handle:
            json.dump({"metrics": metrics}, handle)
        if outcome.get("raise"):
            raise RuntimeError("k6 crashed")
        return SimpleNamespace(returncode=outcome.get("exit", 0))
    return runner


def test_owned_fixture_is_created_before_the_load_and_deleted_after_it(key_path, tmp_path, monkeypatch):
    """The endpoints only own objects parameterize: a fixture before the load (never under load), k6 reads only,
    the cleanup always runs, also when k6 fails."""
    monkeypatch.setattr(load.shutil, "which", lambda name: name)
    for outcome in ({}, {"raise": True}):
        log, calls = [], []
        client = _mock_client(key_path, _dimension_service(log))
        plan = load.plan_load(client, "baseline", workload="reads-dimension-dataset1", rate=None, base=None, duration=None, testid=TAG)
        assert plan.fixture and plan.owned_count == 42 and not plan.excluded
        run = lambda: load.execute(plan, client, run_dir=tmp_path / "runs" / TAG, env={}, runner=_fake_k6(calls, [outcome], log),
                                   sleep=lambda s: None, allow_long=True)
        if outcome:
            with pytest.raises(RuntimeError):
                run()
        else:
            result = run()
            assert len(result.endpoints) == 101 and not result.problems and result.summaries[0]["per_op"]
            assert {e.source for e in result.endpoints} == {"dataset", "owned"}
            assert result.fixture_run.results[-1].cleanup and result.fixture_run.results[-1].ok
        k6_at = log.index("K6 RUN")

        def kind(entry):
            method, path = entry.split(" ", 1)
            op = openapi.match_concrete("dimension", method, path.removeprefix("/api"))
            return openapi.classify(op) if op else "unknown"

        writes = [i for i, entry in enumerate(log) if entry != "K6 RUN" and kind(entry) != "read"]
        setup = [i for i in writes if i < k6_at]
        assert log[0] == "POST /api/dimensions" and log[-1] == f"DELETE /api/dimensions/name/{TAG}_D"  # created first, deleted last
        assert setup and all(log[i].split(" ")[0] in ("POST", "PUT") for i in setup)  # the fixture, before the load
        assert [log[i] for i in writes if i > k6_at] == [f"DELETE /api/dimensions/name/{TAG}_D"]  # nothing written under load
        assert len(calls) == 1 and calls[0]["env"]["K6_NO_USAGE_REPORT"] == "true" and calls[0]["env"]["RTPE_TOKEN_DIMENSION"] == TOKEN
        assert str(tmp_path / "runs" / TAG) == calls[0]["cwd"]
        targets = (tmp_path / "runs" / TAG / "targets.json").read_text(encoding="utf-8")
        assert TOKEN not in targets and f"{TAG}_D" in targets and all(t["method"] in ("GET", "POST") for t in json.loads(targets))


def test_verification_pass_keeps_only_endpoints_that_answer_as_expected(key_path, tmp_path, monkeypatch):
    monkeypatch.setattr(load.shutil, "which", lambda name: name)

    def handler(request):
        if request.method == "POST" and request.url.path.endswith("/formula/function"):  # getDetailedFunctions
            return httpx.Response(500, json={"code": 500})
        if "/configure/credential/name/" in request.url.path:  # negative endpoints: their expected answers
            return httpx.Response(404, json={"errorID": "EVAL-x"})
        if "/scale/name/" in request.url.path and not request.url.path.endswith("/batch"):
            return httpx.Response(404, json={"errorID": "EVAL-y"})
        return httpx.Response(200, json={})

    calls = []
    client = _mock_client(key_path, handler)
    plan = load.plan_load(client, "baseline", workload="reads-evaluation-dataset1", rate=None, base=None, duration=None, testid=TAG)
    result = load.execute(plan, client, run_dir=tmp_path / "runs" / TAG, env={}, runner=_fake_k6(calls), sleep=lambda s: None,
                          allow_long=True)
    bad = [r for r in result.verification if not r["ok"]]
    assert [r["key"] for r in bad] == ["evaluation.getDetailedFunctions"] and bad[0]["status"] == 500
    loaded = {e.key for e in result.endpoints}
    assert "evaluation.getDetailedFunctions" not in loaded and "evaluation.get" in loaded and len(loaded) == 29


def test_stepped_load_stops_at_the_first_failed_gate(key_path, tmp_path, monkeypatch):
    monkeypatch.setattr(load.shutil, "which", lambda name: name)
    calls = []
    client = _mock_client(key_path, lambda request: httpx.Response(200, json={}))
    plan = load.plan_load(client, "stepped", workload="reads-evaluation-dataset1", rate=None, base=None, duration=None, testid=TAG)
    outcomes = [{"p99": 100}, {"p99": 110}, {"p99": 400}, {"p99": 100}]  # step 3: p99 > 1.2 x 100 ms (+50 ms)
    result = load.execute(plan, client, run_dir=tmp_path / "runs" / TAG, env={}, runner=_fake_k6(calls, outcomes), sleep=lambda s: None,
                          allow_long=True)
    assert len(calls) == 3 and result.passed_rate() == 43.5
    assert result.problems and "the first step" in result.problems[0]
    errors = [{"unexpected": 0.0}, {"unexpected": 0.05}]
    calls.clear()
    result = load.execute(plan, client, run_dir=tmp_path / "runs" / "B", env={}, runner=_fake_k6(calls, errors), sleep=lambda s: None,
                          allow_long=True)
    assert len(calls) == 2 and result.passed_rate() == 29.0 and "error rate" in result.problems[0]


def test_live_load_longer_than_10_minutes_needs_the_users_explicit_request(key_path, tmp_path, monkeypatch, capsys):
    """User decision 2026-11-28: no long tests. A live load planned longer than 10 min (5 min for control-developers:
    ask before load over 5 min, user decision 2026-11-28) is refused before anything is sent (no token, no fixture, no
    k6, no run folder) unless --allow-long; sanity stays short; dry runs are never refused."""
    client = _dry_client()
    seconds = {p: load.total_seconds(load.plan_load(client, p, workload="reads-evaluation-dataset1", rate=None, base=None,
                                                     duration=None, testid=TAG).stages)
               for p in ("sanity", "spike", "baseline", "load", "stepped", "breakpoint", "soak")}
    assert [p for p, s in seconds.items() if longrun.is_long(s)] == ["baseline", "load", "stepped", "breakpoint", "soak"]
    five = longrun.limit_for("control-developers")
    assert five == 300 and longrun.limit_for("rtpe-ec") == 600
    assert [p for p, s in seconds.items() if longrun.is_long(s, five)] == ["spike", "baseline", "load", "stepped", "breakpoint", "soak"]
    ten = load.plan_load(client, "baseline", workload="reads-evaluation-dataset1", rate=None, base=None, duration="9m", testid=TAG)
    longrun.check(load.total_seconds(ten.stages), allow_long=False, what="exactly 10 min")  # the limit itself is allowed

    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("a refused run sends nothing"))
    calls = []
    live = _mock_client(key_path, lambda request: httpx.Response(200, json={}))
    owned = load.plan_load(live, "baseline", workload="reads-dimension-dataset1", rate=None, base=None, duration=None, testid=TAG)
    with pytest.raises(longrun.LongRunError, match="planned duration 11m is longer than 5 min"):
        load.execute(owned, live, run_dir=tmp_path / "runs" / TAG, env={}, runner=_fake_k6(calls), sleep=lambda s: None)
    assert calls == [] and not (tmp_path / "runs").exists()

    qa1 = _mock_client(key_path, lambda request: httpx.Response(200, json={}), realm="qa1")  # rtpe_qa.pause: smoke only, no load
    short = load.plan_load(qa1, "sanity", workload="reads-evaluation-dataset1", rate=None, base=None, duration=None, testid=TAG)
    with pytest.raises(GuardError, match="no load in qa1s1"):
        load.execute(short, qa1, run_dir=tmp_path / "runs" / TAG, env={}, runner=_fake_k6(calls), sleep=lambda s: None)
    assert calls == [] and not (tmp_path / "runs").exists()

    def reached(*args, **kwargs):
        raise GuardError("reached load.execute")

    monkeypatch.setattr(load, "execute", reached)
    env = {"PRIVATE_KEY_PATH": key_path}
    argv = ["load", "--realm", "qa2", "--service", "evaluation", "--live", "--profile"]
    for refused in (["baseline"], ["spike"]):  # control-developers: over 5 min
        assert cli.main(argv + refused, env=env) == 2
        err = capsys.readouterr().err
        assert "is longer than 5 min" in err and "--allow-long" in err and "Nothing was sent" in err, refused
    for allowed in (["baseline", "--allow-long"], ["spike", "--allow-long"], ["sanity"]):  # the user asked for it; short runs
        assert cli.main(argv + allowed, env=env) == 2 and "reached load.execute" in capsys.readouterr().err, allowed
    assert cli.main(["load", "--realm", "qa2", "--service", "evaluation", "--profile", "soak"], env={}) == 0
    assert "long run: planned duration 4h2m is longer than 5 min: --live is refused" in capsys.readouterr().out
    assert cli.main(["load-plan", "--realm", "qa2", "--service", "evaluation", "--profile", "spike", "--profile", "baseline"], env={}) == 0
    out = capsys.readouterr().out
    assert " 6m20s* " in out and " 11m* " in out and "* longer than 5 min for control-developers: a live run is refused" in out


def test_performance_gates_per_endpoint_and_the_recorded_baseline(tmp_path):
    client = _dry_client()
    plan = load.plan_load(client, "baseline", workload="reads-lookup-dataset1", rate=None, base=None, duration=None, testid=TAG)
    summary = {"segment": 1, "rate_rps": 2.4, "requests": 1500, "p99_ms": 300, "unexpected_rate": 0, "dropped_iterations": 0,
               "per_op": {"lookup.retrieveRecord_2": {"count": 120, "p95_ms": 900, "p99_ms": 6000, "unexpected_rate": 0},
                          "lookup.getTableMetadataByName": {"count": 120, "p95_ms": 80, "p99_ms": 120, "unexpected_rate": 0.05},
                          "lookup.getAllIdAndNames": {"count": 120, "p95_ms": 15000, "p99_ms": 16000, "unexpected_rate": 0},
                          "lookup.getLinkByID": {"count": 20, "p95_ms": 9000, "p99_ms": 9000, "unexpected_rate": 0.5}}}
    problems = load.gate_segment(plan, summary)
    assert any("retrieveRecord_2: p99 6000 ms > 5000 ms (no baseline yet)" in p for p in problems)
    assert any("getTableMetadataByName: 5.0 % unexpected" in p for p in problems)
    assert not any("getAllIdAndNames" in p or "getLinkByID: p99" in p for p in problems)  # slow by catalog; too few samples
    path = tmp_path / "perf-baselines.yaml"
    good = {**summary, "per_op": {k: m for k, m in summary["per_op"].items() if k == "lookup.getTableMetadataByName"}}
    load.record_baseline(plan, client.target, good, TAG, path=path)
    recorded = load.load_baselines(path)[load.baseline_key(client.target, plan.workload)]
    assert recorded["endpoints"]["lookup.getTableMetadataByName"] == {"p95_ms": 80, "p99_ms": 120, "samples": 120}
    plan.baseline = recorded["endpoints"]
    slower = {**good, "per_op": {"lookup.getTableMetadataByName": {"count": 120, "p95_ms": 85, "p99_ms": 300, "unexpected_rate": 0}}}
    assert load.gate_endpoints(plan, slower) == ["lookup.getTableMetadataByName: p99 300 ms > 1.2 x baseline 120 ms"]


def test_planner_offers_the_read_workloads_and_respects_accounts():
    p = planner.plan_test(service="dimension", operation_id="getAttributeValue_10", test_type="load", realm="qa2")
    assert p.chosen.asset.id == "load:reads-dimension-dataset1" and p.chosen.target.service_account.name == "control-developers"
    assert p.chosen.argv[:5] == ["load", "--profile", "stepped", "--workload", "reads-dimension-dataset1"] and "--rate" not in p.chosen.argv
    assert any("fixture is created before the load" in n for n in p.chosen.notes)
    perf = planner.plan_test(service="uom", test_type="performance", realm="qa2")
    assert perf.service_wide and perf.cover[0].argv[2] == "baseline" and perf.cover[0].asset.id == "load:reads-uom-dataset1"
    assert all(openapi.classify(o) != "read" for o in perf.uncovered)  # writes under load stay with the k6 suite (EC account)
    cp = planner.plan_test(service="lookup", operation_id="getAllIdAndNames", test_type="soak", realm="qa2", dataset="companyp-default")
    assert cp.chosen.asset.id == "load:reads-lookup-companyp-default" and cp.chosen.target.suite == "customer_like"
    assert cp.chosen.target.service_account.name == "company-p"
    gap = planner.plan_test(service="prontoui", operation_id="getMenus", test_type="load", realm="qa2", service_account="company-p")
    assert any(c.asset.id == "load:reads-prontoui-companyp-default" and "account gap" in c.problem for c in gap.unusable)


def test_matrix_counts_load_types_for_every_eligible_read_endpoint():
    m = coverage.build_matrix()
    for service, row in m["summary"].items():
        reads = len(readload.eligible_reads(service))
        for column in ("load", "soak/spike/stress", "performance"):
            assert row["columns"][column]["covered"] >= reads, (service, column)
    assert m["assets"]["load:reads-dimension-dataset1"]["writes"] and m["assets"]["load:reads-dimension-dataset1"]["role"] == "read-load"
    assert "fixture only" in coverage.matrix_markdown(m)


def test_verified_live_reads_per_endpoint_results_of_load_reports():
    report = {"live": True, "kind": "load-stepped", "testid": TAG, "when_utc": "2026-11-28T00:00:00+00:00",
              "data": {"workload": "reads-uom-dataset1", "endpoints": [{"key": "uom.GetUom"}, {"key": "uom.GetUomCategory"}],
                       "verification": [{"key": "uom.SearchProduct", "ok": False}],
                       "summaries": [{"per_op": {"uom.GetUom": {"unexpected_rate": 0}, "uom.GetUomCategory": {"unexpected_rate": 0.2}}}]}}
    assert verified.extract(report) == {"uom.GetUom": {"load:reads-uom-dataset1": "pass"},
                                        "uom.GetUomCategory": {"load:reads-uom-dataset1": "fail"},
                                        "uom.SearchProduct": {"load:reads-uom-dataset1": "fail"}}
    assert verified.extract({**report, "kind": "recipe-loadfix-reads-uom-dataset1", "data": [{"call": "uom.saveUserData", "ok": True}]}) == {}


def test_cli_load_and_load_plan_dry_runs(capsys):
    assert cli.main(["load", "--realm", "qa2", "--service", "lookup", "--profile", "baseline"], env={}) == 0
    out = capsys.readouterr().out
    assert "reads-lookup-dataset1 (dataset1): 12 endpoints" in out and "known failure" in out and "Run-owned fixture" in out
    assert "DRY_RUN: nothing was sent" in out and TOKEN not in out
    assert cli.main(["load-plan", "--realm", "qa2", "--profile", "baseline", "--profile", "stepped"], env={}) == 0
    out = capsys.readouterr().out
    for service in readload.model()["services"]:
        assert f"\n{service} " in out
    assert "Prometheus       : nothing is written" in out and "avoid (UTC)" in out
    assert cli.main(["load-plan", "--realm", "qa2", "--service-account", "company-p", "--service", "prontoui"], env={}) == 0
    assert "account gap" in capsys.readouterr().out
    assert cli.main(["load", "--realm", "qa2", "--service", "uom", "--profile", "stepped", "--record-baseline"], env={}) == 2
