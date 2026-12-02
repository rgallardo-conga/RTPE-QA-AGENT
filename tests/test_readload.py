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
from rtpe_qa.sweep import Resolver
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


def test_a_subset_keeps_0_2_rps_per_endpoint_at_a_lower_rate_and_writes_nothing(key_path, tmp_path, monkeypatch):
    """Coordinator 2026-12-01 (qa1 performance runs): under half the serving cluster's ceiling, dimension takes 47 of its
    101 read endpoints at 0.2 rps each (9.4 rps), without the run-owned fixture; the rest are listed, not loaded."""
    monkeypatch.setattr(load.shutil, "which", lambda name: name)
    log, calls = [], []
    client = _mock_client(key_path, _dimension_service(log))
    plan = load.plan_load(client, "baseline", workload="reads-dimension-dataset1", rate=None, base=None, duration="4m",
                          testid=TAG, max_endpoints=47)
    assert plan.fixture is None and plan.owned is None and plan.owned_count == 0 and len(plan.targets) == 47
    assert load.peak(plan.stages) == 9.4 and {t.source for t in plan.targets} == {"dataset"}
    assert len(plan.excluded) == 101 - 47 and len(plan.skip_keys) == 42
    assert any("subset: 47 of 101 endpoints" in n for n in plan.notes)
    result = load.execute(plan, client, run_dir=tmp_path / "runs" / TAG, env={}, runner=_fake_k6(calls, [{}], log),
                          sleep=lambda s: None, live_resolver=Resolver(client.target, fetch=None))
    assert len(result.endpoints) == 47 and not result.problems and result.fixture_run is None

    def kind(entry):
        method, path = entry.split(" ", 1)
        op = openapi.match_concrete("dimension", method, path.removeprefix("/api"))
        return openapi.classify(op) if op else "unknown"

    assert all(kind(entry) == "read" for entry in log if entry != "K6 RUN")  # no fixture: nothing written
    with pytest.raises(GuardError):
        load.plan_load(client, "baseline", workload="evaluation-dataset1", rate=None, base=None, duration=None,
                       testid=TAG, max_endpoints=5)  # hand-written workloads have no subset


def test_match_selects_the_reads_and_runs_the_fixture_only_for_its_own(key_path, tmp_path, monkeypatch):
    """Coordinator 2026-12-01 (the 71 endpoints without a qa1 performance verdict): dimension's 42 attribute reads with
    their fixture in one run, its 12 search routes without it in another, each at 0.2 rps per selected endpoint."""
    monkeypatch.setattr(load.shutil, "which", lambda name: name)
    client = _dry_client()
    search = load.plan_load(client, "baseline", workload="reads-dimension-dataset1", rate=None, base=None, duration="4m",
                            testid=TAG, match="^search")
    assert search.fixture is None and search.owned_count == 0 and len(search.targets) == 12 and load.peak(search.stages) == 2.4
    assert {t.op.rstrip("_012345") for t in search.targets} == {"searchAdvanced", "searchSimpleQueryString"}
    assert len(search.skip_keys) == 42 and dict(search.excluded)["dimension.getAttributeValue_10"] == "not in this run (--match ^search)"
    assert any(n.startswith("subset: 12 of 101 endpoints (--match ^search)") for n in search.notes)
    log, calls = [], []
    live = _mock_client(key_path, _dimension_service(log))
    attrs = load.plan_load(live, "baseline", workload="reads-dimension-dataset1", rate=None, base=None, duration="4m",
                           testid=TAG, match="Attribute")
    assert attrs.fixture and attrs.owned_count == 42 and attrs.targets == [] and load.peak(attrs.stages) == 8.4
    result = load.execute(attrs, live, run_dir=tmp_path / "runs" / TAG, env={}, runner=_fake_k6(calls, [{}], log),
                          sleep=lambda s: None, live_resolver=Resolver(live.target, fetch=None))
    assert len(result.endpoints) == 42 and {e.source for e in result.endpoints} == {"owned"} and not result.problems
    sent = {t["key"] for t in json.loads((tmp_path / "runs" / TAG / "targets.json").read_text(encoding="utf-8"))}
    assert sent == {e.key for e in result.endpoints} and all("Attribute" in k for k in sent)
    assert log[0] == "POST /api/dimensions" and log[-1] == f"DELETE /api/dimensions/name/{TAG}_D"  # the fixture, then its cleanup
    with pytest.raises(GuardError, match="--match"):
        load.plan_load(client, "baseline", workload="reads-dimension-dataset1", rate=None, base=None, duration=None,
                       testid=TAG, match="(")


def test_uom_reads_by_id_use_an_own_category_and_companyp_keeps_user_data_only():
    """dataset1 parameterizes neither GetUomCategoryById nor GetUomById: the uom fixture creates one run-tagged category
    with its base unit (deleted with the category: no unit delete, uom-batch-delete-500). CompanyP's category create is
    a known 500 (uom-create-category-500-companyp): its fixture keeps the user data only."""
    cd = readload.owned_spec("uom", "control-developers")
    assert {o.key for o in readload.owned_ops("uom", cd)} == {"uom.GetUomById", "uom.GetUomCategoryById", "uom.getUserData"}
    steps = readload.fixture_recipe("uom", "control-developers", "reads-uom-dataset1")["steps"]
    assert [s["id"] for s in steps] == ["save_user_data", "create_uom_category"]
    assert steps[1]["cleanup"]["call"] == "uom.DeleteCategory" and steps[1]["body"]["baseUom"]["uomCode"] == "${BASE}"
    cp = readload.owned_spec("uom", "company-p")
    assert {o.key for o in readload.owned_ops("uom", cp)} == {"uom.getUserData"}
    assert [s["id"] for s in readload.fixture_recipe("uom", "company-p", "reads-uom-companyp-default")["steps"]] == ["save_user_data"]
    client = _dry_client()
    plan = load.plan_load(client, "baseline", workload="reads-uom-dataset1", rate=0.8, base=None, duration="4m", testid=TAG,
                          match="^(GetUomById|GetUomCategoryById|getUserData|SearchProduct)$")
    assert [t.key for t in plan.targets] == ["uom.SearchProduct"] and plan.owned_count == 3 and len(plan.fixture["steps"]) == 2
    rendered = readload.owned_endpoints(client, "uom", plan.owned, lambda v: str(v).replace("${CAT}", f"{TAG}_CAT")
                                        .replace("${BASE}", f"{TAG}_BASE").replace("${UD}", f"{TAG}_UD"))
    urls = {e.key: e.variants[0].url for e in rendered}
    assert urls["uom.GetUomCategoryById"].endswith(f"/pop/uom/category/id/{TAG}_CAT")
    assert urls["uom.GetUomById"].endswith(f"/pop/uom/unit/id/{TAG}_BASE")


def test_the_ec_tenant_lists_take_no_values_and_run_only_with_an_ec_account():
    """Coordinator 2026-12-01: lookup GET /table answers 500 for Control Developers (lookup-list-500-control-developers);
    measure it with rtpe-ec in qa2, where it answers 200. The EC accounts hold no cataloged dataset: their workloads
    read only what takes no value, accepted only with a 2xx, without a fixture."""
    from rtpe_qa.target import load_service_accounts

    assert readload.static_ops("reads-lookup-ec-lists") == frozenset({"lookup.getAllIdAndNames"})
    prontoui = readload.static_ops("reads-prontoui-ec-lists")
    assert "prontoui.getLookups" in prontoui and "prontoui.getMenus" in prontoui
    for key in readload.static_ops("reads-lookup-ec-lists") | prontoui:
        op = openapi.find(*key.split(".", 1))
        assert not op.path_params and not op.has_body and not any(p.where == "query" and p.required for p in op.params), key
    assert "reads-dimension-ec-lists" not in readload.names()
    with pytest.raises(GuardError, match="Unknown read workload"):
        readload.parse("reads-dimension-ec-lists")
    assert readload.dataset_for_account(load_service_accounts()["rtpe-ec"]) == "ec-lists"
    # per service: the first dataset the account holds that covers it (the EC lists cover lookup and prontoui only)
    assert readload.dataset_for_account(load_service_accounts()["rtpe-ec"], "lookup") == "ec-lists"
    assert readload.dataset_for_account(load_service_accounts()["rtpe-ec"], "conversion") == "ec-own"
    assert readload.dataset_for_account(load_service_accounts()["control-developers"], "conversion") == "dataset1"
    ec = _dry_client("rtpe-ec", suite="heavy", dataset=None)
    plan = load.plan_load(ec, "baseline", workload="reads-lookup-ec-lists", rate=0.2, base=None, duration="4m", testid=TAG)
    only = plan.targets[0]
    assert [t.key for t in plan.targets] == ["lookup.getAllIdAndNames"] and only.accepts(200) and not only.accepts(404)
    assert plan.fixture is None and load.peak(plan.stages) == 0.2 and only.variants[0].url.endswith("/api/table")
    with pytest.raises(GuardError, match="does not hold"):
        load.plan_load(_dry_client(), "baseline", workload="reads-lookup-ec-lists", rate=None, base=None, duration=None, testid=TAG)
    default = planner.plan_test(service="prontoui", operation_id="getMenus", test_type="performance", realm="qa2")
    assert default.chosen.asset.id == "load:reads-prontoui-dataset1"  # the default account's workload stays first
    chosen = planner.plan_test(service="lookup", operation_id="getAllIdAndNames", test_type="performance", realm="qa2",
                               service_account="rtpe-ec")
    assert chosen.chosen.asset.id == "load:reads-lookup-ec-lists" and chosen.chosen.target.suite == "heavy"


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

    qa1 = _mock_client(key_path, lambda request: httpx.Response(200, json={}), realm="qa1")
    short = load.plan_load(qa1, "sanity", workload="reads-evaluation-dataset1", rate=None, base=None, duration=None, testid=TAG)
    from rtpe_qa import pause

    with pytest.MonkeyPatch.context() as mp:  # a realm without load (load defaults to none where writes is smoke)
        mp.setattr(pause, "_info", lambda realm: {"writes": "smoke"})
        with pytest.raises(GuardError, match="no load in qa1s1"):
            load.execute(short, qa1, run_dir=tmp_path / "runs" / TAG, env={}, runner=_fake_k6(calls), sleep=lambda s: None)
    assert calls == [] and not (tmp_path / "runs").exists()
    pause.check_load("qa1s1", "load sanity")  # qa1 itself allows load since 2026-12-01 (user decision)

    def reached(*args, **kwargs):
        raise GuardError("reached load.execute")

    monkeypatch.setattr(load, "execute", reached)
    env = {"PRIVATE_KEY_PATH": key_path}
    argv = ["load", "--realm", "qa2", "--service", "evaluation", "--live", "--profile"]
    for refused in (["baseline"], ["spike"]):  # control-developers: over 5 min
        assert cli.main(argv + refused, env=env) == 2
        err = capsys.readouterr().err
        assert "is longer than 5 min" in err and "--allow-long" in err and "Nothing was sent" in err, refused
    for allowed in (["baseline", "--allow-long"], ["spike", "--allow-long"], ["sanity"], ["short"]):  # asked for; short runs
        assert cli.main(argv + allowed, env=env) == 2 and "reached load.execute" in capsys.readouterr().err, allowed
    assert cli.main(["load", "--realm", "qa2", "--service", "evaluation", "--profile", "soak"], env={}) == 0
    assert "long run: planned duration 4h2m is longer than 5 min: --live is refused" in capsys.readouterr().out
    assert cli.main(["load-plan", "--realm", "qa2", "--service", "evaluation", "--profile", "spike", "--profile", "baseline"], env={}) == 0
    out = capsys.readouterr().out
    assert " 6m20s* " in out and " 11m* " in out and "* longer than 5 min for control-developers: a live run is refused" in out


def test_performance_gates_per_endpoint_and_the_recorded_baseline(tmp_path):
    client = _dry_client()
    plan = load.plan_load(client, "baseline", workload="reads-lookup-dataset1", rate=None, base=None, duration=None, testid=TAG)
    plan.baseline = {}  # the first run, whatever catalog/perf-baselines.yaml holds by now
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
    assert recorded["endpoints"]["lookup.getTableMetadataByName"] == {"p95_ms": 80, "p99_ms": 120, "samples": 120, "run": TAG}
    plan.baseline = recorded["endpoints"]
    slower = {**good, "per_op": {"lookup.getTableMetadataByName": {"count": 120, "p95_ms": 85, "p99_ms": 300, "unexpected_rate": 0}}}
    assert load.gate_endpoints(plan, slower) == ["lookup.getTableMetadataByName: p99 300 ms > 1.2 x baseline 120 ms"]
    # a selected run (--match) updates only what it measured: the other endpoints keep their values and their run
    later = "QA202612020130LOAD"
    links = {**summary, "per_op": {"lookup.getLinkByID": {"count": 60, "p95_ms": 90, "p99_ms": 110, "unexpected_rate": 0}}}
    load.record_baseline(plan, client.target, links, later, path=path)
    merged = load.load_baselines(path)[load.baseline_key(client.target, plan.workload)]
    assert merged["run"] == later and merged["endpoints"]["lookup.getLinkByID"]["run"] == later
    assert merged["endpoints"]["lookup.getTableMetadataByName"] == {"p95_ms": 80, "p99_ms": 120, "samples": 120, "run": TAG}


def test_planner_offers_the_read_workloads_and_respects_accounts():
    p = planner.plan_test(service="dimension", operation_id="getAttributeValue_10", test_type="load", realm="qa2")
    assert p.chosen.asset.id == "load:reads-dimension-dataset1" and p.chosen.target.service_account.name == "control-developers"
    assert p.chosen.argv[:5] == ["load", "--profile", "stepped", "--workload", "reads-dimension-dataset1"] and "--rate" not in p.chosen.argv
    assert any("fixture is created before the load" in n for n in p.chosen.notes)
    perf = planner.plan_test(service="uom", test_type="performance", realm="qa2")
    assert perf.service_wide and perf.cover[0].argv[2] == "baseline" and perf.cover[0].asset.id == "load:reads-uom-dataset1"
    assert all(openapi.classify(o) != "read" for o in perf.uncovered)  # writes under load stay with the k6 suite (EC account)
    cp = planner.plan_test(service="lookup", operation_id="getAllIdAndNames", test_type="soak", realm="qa2", dataset="companyp-default",
                           service_account="company-p")  # company-p asks before every use: only when chosen explicitly
    assert cp.chosen.asset.id == "load:reads-lookup-companyp-default" and cp.chosen.target.suite == "customer_like"
    assert cp.chosen.target.service_account.name == "company-p"
    alone = planner.plan_test(service="lookup", operation_id="getAllIdAndNames", test_type="soak", realm="qa2",
                              dataset="companyp-default")
    assert alone.chosen is None and any("needs the user's approval" in c.problem for c in alone.unusable)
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


def test_verified_live_reads_per_endpoint_results_of_load_reports(tmp_path, monkeypatch):
    """Per endpoint and per test type of the run's profile (a stepped run verifies the load column only); reports
    written before the verdicts per type are read with the profile's load-type types. The run folder's k6 files
    (targets.json is a list) are not reports."""
    report = {"live": True, "kind": "load-stepped", "testid": TAG, "when_utc": "2026-11-28T00:00:00+00:00",
              "data": {"workload": "reads-uom-dataset1", "endpoints": [{"key": "uom.GetUom"}, {"key": "uom.GetUomCategory"}],
                       "verification": [{"key": "uom.SearchProduct", "ok": False}],
                       "summaries": [{"per_op": {"uom.GetUom": {"unexpected_rate": 0}, "uom.GetUomCategory": {"unexpected_rate": 0.2}}}]}}
    assert verified.extract(report) == {"uom.GetUom": {"load:reads-uom-dataset1@load": "pass"},
                                        "uom.GetUomCategory": {"load:reads-uom-dataset1@load": "fail"},
                                        "uom.SearchProduct": {"load:reads-uom-dataset1@load": "fail"}}
    assert verified.extract({**report, "kind": "recipe-loadfix-reads-uom-dataset1", "data": [{"call": "uom.saveUserData", "ok": True}]}) == {}
    from rtpe_qa import report as report_mod

    run = tmp_path / TAG
    run.mkdir()
    (run / "load-stepped.json").write_text(json.dumps(report), encoding="utf-8")
    (run / "targets.json").write_text(json.dumps([{"key": "uom.GetUom", "variants": []}]), encoding="utf-8")
    monkeypatch.setattr(report_mod, "runs_dir", lambda: tmp_path)
    assert verified.live_reports() == [report]


def test_short_load_verifies_load_and_performance_at_the_p95_rate_within_5_minutes():
    """User request 2026-11-30: short loads (at most 5 min, low rate) for load and performance of the read endpoints.
    The short profile runs at the p95 start rate and never above it; load verdicts for every endpoint that got samples,
    performance only with min_samples; the matrix counts them in those two columns, never in soak/spike/stress."""
    client = _dry_client()
    plan = load.plan_load(client, "short", workload="reads-uom-dataset1", rate=None, base=None, duration=None, testid=TAG)
    assert load.peak(plan.stages) == 1 and load.total_seconds(plan.stages) == 300  # uom: p95 start 1 rps
    assert not longrun.is_long(300, longrun.limit_for("control-developers"))  # the 5-min limit itself is allowed
    evaluation = load.plan_load(client, "short", workload="reads-evaluation-dataset1", rate=None, base=None, duration=None, testid=TAG)
    assert load.peak(evaluation.stages) == 29
    with pytest.raises(GuardError, match="at most at the p95 start rate"):
        load.plan_load(client, "short", workload="reads-uom-dataset1", rate=2, base=None, duration=None, testid=TAG)
    e1, e2, e3, e4, e5 = plan.targets[:5]
    m = lambda n, p99=200, bad=0.0: {"count": n, "p95_ms": 100, "p99_ms": p99, "unexpected_rate": bad}  # noqa: E731
    run = {"segment": 1, "exit_code": 0, "dropped_iterations": 0, "requests": 300,
           "per_op": {e1.key: m(60), e2.key: m(20), e3.key: m(60, p99=9000), e5.key: m(20, bad=0.5)}}
    result = load.LoadResult(endpoints=[e1, e2, e3, e5], summaries=[run],
                             verification=[{"key": e.key, "ok": e is not e4} for e in (e1, e2, e3, e4, e5)])
    assert load.endpoint_verdicts(plan, result) == {
        e1.key: {"load": "pass", "performance": "pass"},
        e2.key: {"load": "pass"},  # 20 samples: latency reported, not judged
        e3.key: {"load": "pass", "performance": "fail"},  # p99 9000 ms > 5000 ms without a baseline
        e4.key: {"load": "fail", "performance": "fail"},  # rejected by the verification pass
        e5.key: {"load": "fail"}}
    saturated = load.endpoint_verdicts(plan, load.LoadResult(endpoints=[e1, e2], summaries=[{**run, "dropped_iterations": 3}]))
    assert saturated == {e1.key: {"load": "fail", "performance": "fail"}, e2.key: {"load": "fail"}}
    aborted = load.endpoint_verdicts(plan, load.LoadResult(endpoints=[e1, e5], summaries=[{**run, "exit_code": 99}]))
    assert aborted == {e5.key: {"load": "fail"}}  # an incomplete run verifies nothing; the endpoint that failed still fails
    report = {"live": True, "kind": "load-short", "data": {"workload": "reads-uom-dataset1", "profile": "short",
                                                           "verdicts": {e1.key: {"load": "pass", "performance": "pass"}}}}
    assert verified.extract(report) == {e1.key: {"load:reads-uom-dataset1@load": "pass",
                                                 "load:reads-uom-dataset1@performance": "pass"}}
    type_cols = {t: v["column"] for t, v in coverage.type_catalog()["types"].items()}
    good = {"load:reads-uom-dataset1@load", "load:reads-uom-dataset1@performance", "sweep"}
    assert coverage._good_for_column(good, "load", type_cols) == {"load:reads-uom-dataset1", "sweep"}
    assert coverage._good_for_column(good, "performance", type_cols) == {"load:reads-uom-dataset1", "sweep"}
    assert coverage._good_for_column(good, "soak/spike/stress", type_cols) == {"sweep"}
    assert load.profile_types("sanity") == () and load.profile_types("baseline") == ("performance",)


def test_k6_targets_send_form_bodies_as_the_agent_sends_them():
    """Form-encoded reads (dimension batchRetrieveNodesByName/ById) reach k6 form-encoded, as the agent's client sends
    them (qa2 2026-11-30, QA2026113021410NCE: a JSON string under the form content type answered unexpectedly and k6
    aborted); DIM1's advanced searches accept the documented 404 DIM-010006 (no search index)."""
    client = _dry_client()
    planned = client.plan("dimension", "batchRetrieveNodesByName_5", path={"dimName": "DIM1"}, body={"name": ["7", "8"]})
    variant = readload.k6_variant(planned)
    assert variant["headers"]["Content-Type"] == "application/x-www-form-urlencoded" and variant["body"] == "name=7&name=8"
    plan = load.plan_load(client, "short", workload="reads-dimension-dataset1", rate=None, base=None, duration=None, testid=TAG)
    search = {e.key: e for e in plan.targets}["dimension.searchAdvanced_4"]
    assert search.accepts(404) and search.accepts(200)


def test_cli_load_and_load_plan_dry_runs(capsys, busy_windows):
    assert cli.main(["load", "--realm", "qa2", "--service", "lookup", "--profile", "baseline"], env={}) == 0
    out = capsys.readouterr().out
    assert "reads-lookup-dataset1 (dataset1): 12 endpoints" in out and "known failure" in out and "Run-owned fixture" in out
    assert "DRY_RUN: nothing was sent" in out and TOKEN not in out
    assert cli.main(["load-plan", "--realm", "qa2", "--profile", "baseline", "--profile", "stepped"], env={}) == 0
    out = capsys.readouterr().out
    for service in readload.model()["services"]:
        assert f"\n{service} " in out
    assert "Prometheus       : nothing is written" in out and "busy (UTC)       : Mon,Tue,Wed,Thu,Fri 04:40-13:00 UTC on qa2usc" in out
    assert cli.main(["load-plan", "--realm", "qa2", "--service-account", "company-p", "--service", "prontoui"], env={}) == 0
    assert "account gap" in capsys.readouterr().out
    assert cli.main(["load", "--realm", "qa2", "--service", "uom", "--profile", "stepped", "--record-baseline"], env={}) == 2

def test_the_ec_accounts_read_their_own_run_tagged_mini_dataset():
    """User request 2026-12-02 ("RTPE-EC no tiene dataset1, así que usaría sus propios datos con run tag"): the EC accounts'
    read workloads read the tenant's lists and the objects of one run-owned fixture (ec_own), never a dataset value."""
    target = resolve_target("qa2", suite="heavy", service_account="rtpe-ec", env={})
    http = Http(dry_run=True)
    client = GenericClient(target, http, TokenProvider(target, http, dry_run=True), guard=DataGuard(TAG))
    spec = readload.owned_for("prontoui", "rtpe-ec", "ec-own")
    assert spec["scope"] == "." and spec["bind"]["name"] == "${UD}" and spec["bind"]["columnSpec"] == "nameKey;${D}=1"
    assert readload.owned_for("lookup", "rtpe-ec", "ec-own")["bind"]["columnSpec"] == "data;col1"
    plan = load.plan_load(client, "baseline", workload="reads-dimension-ec-own", rate=None, base=None, duration="4m", testid=TAG)
    assert plan.fixture and plan.owned_count == 101 and not [t for t in plan.targets if t.source == "dataset"]
    assert plan.fixture["steps"][0]["call"] == "dimension.createDimension" and all(s["critical"] for s in plan.fixture["steps"])
    text = json.dumps(plan.fixture)
    assert not any(v in text for v in ('"DIM1"', '"LOOKUP1"', '"PM1"', '"CURR1"'))  # no dataset1 value
    assert "${param.currency}" in text  # the tenant's own currency, read from its list (a value only)
    # an unconfigured tenant or object answers its documented 404 (catalog/sweep.yaml expect), as for a dataset tenant:
    # RTPE-EC has no iteration limits and the fixture method no preprocessor (QA202612021559RQWW, verification pass)
    evaluation = readload.owned_endpoints(client, "evaluation", readload.owned_for("evaluation", "rtpe-ec", "ec-own"),
                                          lambda v: v)
    by_key = {e.key: e for e in evaluation}
    assert by_key["evaluation.get_1"].accepts(404) and by_key["evaluation.get_3"].accepts(404)
    assert not by_key["evaluation.getAll_3"].accepts(404) and by_key["evaluation.getAll_3"].accepts(200)

def test_the_contract_sweep_of_an_ec_account_reads_its_run_owned_fixture(capsys):
    assert cli.main(["sweep", "--realm", "qa2", "--service-account", "rtpe-ec", "--fixture", "ec_own"], env={}) == 0
    out = capsys.readouterr().out
    assert "DRY_RUN: nothing was sent. Fixture of 19 steps" in out and f"/dimensions/name/" in out
    planned = [line for line in out.splitlines() if line.strip().startswith("GET ")]
    assert len(planned) > 150 and not any(v in line for line in planned for v in ("/DIM1", "/LOOKUP1", "/PM1"))


def test_the_own_data_covers_the_reads_qa2usc_had_no_verdict_for_and_creates_currencies_only_where_deletes_work():
    """2026-12-02: the 23 reads without a load verdict on qa2usc. The own pair of currencies exists only for the accounts of
    the standing currency rule (catalog/approvals.yaml restricted_tools.upsert_currency), the uom category only for rtpe-ec3."""
    from rtpe_qa import catalog

    standing = set(catalog.load("approvals")["restricted_tools"]["upsert_currency"]["standing"]["accounts"])
    own = readload.model()["ec_own"]
    currency_steps = [st for st in own["load_steps"] if str(st["call"]).startswith("conversion.upsertCurrency")]
    assert currency_steps and all(set(st["accounts"]) <= standing for st in currency_steps)
    for account, dataset_services in (("rtpe-ec", None), ("rtpe-ec2", None), ("rtpe-ec3", None)):
        conversion = readload.owned_for("conversion", account, "ec-own")
        calls = [st["call"] for st in conversion["fixture_steps"]]
        assert ("conversion.upsertCurrencyOne" in calls) == (account in standing)
        keys = {op.key for op in readload.owned_ops("conversion", conversion)}
        assert ("conversion.conversionFetch" in keys) == (account in standing)
        uom = readload.owned_ops("uom", readload.owned_for("uom", account, "ec-own"))
        assert ({"uom.GetUomById", "uom.GetUomCategoryById"} <= {op.key for op in uom}) == (account == "rtpe-ec3")
        assert "uom.ResolveProductUom" in {op.key for op in uom}
        assert {"evaluation.getFunctionByName", "evaluation.getScaleMetadata", "evaluation.get"} <= {
            op.key for op in readload.owned_ops("evaluation", readload.owned_for("evaluation", account, "ec-own"))}
    search = {op.key for op in readload.owned_ops("dimension", readload.owned_for("dimension", "rtpe-ec", "ec-own"))}
    assert {"dimension.searchAdvanced", *(f"dimension.searchAdvanced_{i}" for i in range(1, 6))} <= search
    # the negative reads keep their documented answers and the real ones stay 2xx only
    target = resolve_target("qa2", suite="heavy", service_account="rtpe-ec", env={})
    http = Http(dry_run=True)
    client = GenericClient(target, http, TokenProvider(target, http, dry_run=True), guard=DataGuard(TAG))
    evaluation = {e.key: e for e in readload.owned_endpoints(client, "evaluation", readload.owned_for("evaluation", "rtpe-ec", "ec-own"),
                                                             lambda v: v)}
    assert evaluation["evaluation.get"].accepts(404) and not evaluation["evaluation.get"].accepts(200)
    assert evaluation["evaluation.requestBatch"].accepts(200) and not evaluation["evaluation.requestBatch"].accepts(404)
    assert evaluation["evaluation.getFunctionByName"].accepts(200) and not evaluation["evaluation.getFunctionByName"].accepts(404)
    assert evaluation["evaluation.getFunctionByName"].variants[0].url.endswith("/formula/function/ABS")
