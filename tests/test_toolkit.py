import json
from pathlib import Path

import httpx
import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rtpe_qa import catalog, cli, coverage, executors, load, observe, openapi, preflight, recipe, report, schema, security, sweep
from rtpe_qa.auth import TokenProvider
from rtpe_qa.generic import GenericClient
from rtpe_qa.http import Http
from rtpe_qa.protected import DataGuard, ProtectedDataError
from rtpe_qa.target import GuardError, resolve_target

TAG = "QA202611191200ABCD"
TOKEN = {"access_token": "t" * 40, "expires_in": 7200}


@pytest.fixture()
def key_path(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "privatekey.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(path)


def make(handler, key_path, suite="functional", account=None, realm="qa2", dataset=None):
    target = resolve_target(realm, suite=suite, service_account=account, dataset=dataset, env={})

    def wrapped(request):
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json=TOKEN)
        return handler(request)

    http = Http(dry_run=False, transport=httpx.MockTransport(wrapped))
    return GenericClient(target, http, TokenProvider(target, http, dry_run=False, key_path=key_path), guard=DataGuard(TAG))


# ----------------------------------------------------------------------------- generic client additions

def test_headers_declared_only_and_auth_reserved():
    client = make(lambda r: httpx.Response(200), None)
    planned = client.plan("lookup", "getTableMetadataByName", path={"table-name": "LOOKUP1"}, headers={"pros-rtpe-cache": "false"})
    assert planned.headers == {"pros-rtpe-cache": "false"} and "pros-rtpe-cache: false" in planned.describe()
    with pytest.raises(GuardError, match="unknown parameter"):
        client.plan("lookup", "getTableMetadataByName", path={"table-name": "LOOKUP1"}, headers={"X-Evil": "1"})


def test_currency_ownership_by_tag_and_body_names():
    client = make(lambda r: httpx.Response(200), None)
    client.plan("conversion", "deleteCurrency", path={"id": f"{TAG}_C"})
    with pytest.raises(ProtectedDataError, match="cataloged dataset|not created"):
        client.plan("conversion", "deleteCurrency", path={"id": "CUR1"})
    client.plan("conversion", "upsertCurrencyOne", body={"id": f"{TAG}_C", "label": {"value": "x"}})
    with pytest.raises(ProtectedDataError):
        client.plan("conversion", "upsertCurrencyOne", body={"id": "CURR7"})
    # columns[].name are parts of the table, not other objects
    client.plan("lookup", "createTableMetadata", body={"name": f"{TAG}_L", "columns": [{"name": "col1"}]})
    # a batch without its own name: every element must carry the tag
    with pytest.raises(ProtectedDataError):
        client.plan("conversion", "upsertCurrency", body={"currencies": [{"id": f"{TAG}_A"}, {"id": "CUR5"}]})


def test_forbidden_set():
    forbidden = {o.key for o in openapi.load_operations() if openapi.is_forbidden(o)}
    assert {"lookup.truncateTable", "dimension.clearCache", "conversion.deleteVersion"} <= forbidden
    assert "conversion.deleteCurrency" not in forbidden and "lookup.upsertSingleScopeBatchRecords" not in forbidden


def test_matrix_params_are_not_escaped():
    client = make(lambda r: httpx.Response(200), None, suite="health")
    planned = client.plan("lookup", "retrieveRecord_2", path={"table-name": "LOOKUP1", "columnSpec": "data;col1", "scope": "nameKey;DIM1=7"})
    assert planned.url.endswith("/table/name/LOOKUP1/data;col1/nameKey;DIM1=7")


# ----------------------------------------------------------------------------- schema

def test_schema_validate_and_example():
    op = openapi.find("dimension", "getDimensionMetadata_1")
    assert schema.check_response(op, 200, {"name": "DIM1", "aspects": [{"name": "L", "id": "x"}]}) == []
    assert schema.check_response(op, 200, {"name": 5, "aspects": "no"})
    body = schema.example("lookup", openapi.request_schema(openapi.find("lookup", "createTableMetadata")))
    assert "name" in body and "columns" in body


def test_schema_accepts_openapi_31_type_lists():
    """lookup ColumnDTO documents currency/unit as type: [string, "null"]: the validator must not crash (live sweep 2026-11-27)."""
    nullable_string = {"type": ["string", "null"]}
    assert schema.validate("lookup", nullable_string, None) == [] and schema.validate("lookup", nullable_string, "EUR") == []
    assert schema.validate("lookup", nullable_string, 5) == ["$: expected string, got int"]
    assert schema.example("lookup", {"type": ["integer", "null"]}) == 0
    op = openapi.find("lookup", "getTableMetadataByName")
    columns = [{"name": "col1", "dataType": "DECIMAL", "currency": None, "unit": "Each", "perQuantity": 1}]
    assert not [e for e in schema.check_response(op, 200, {"name": "T", "columns": columns}) if "columns" in e]


# ----------------------------------------------------------------------------- sweep

def test_extract():
    data = {"aspects": [{"name": "LEVEL1", "id": "a"}, {"name": "LEVEL5", "id": "b"}], "items": [{"x": 1}]}
    assert sweep.extract(data, "aspects[name=LEVEL5].id") == "b"
    assert sweep.extract(data, "aspects[-1].id") == "b"
    assert sweep.extract({"data": [{"code": "USD"}]}, "first.code") == "USD"
    with pytest.raises(sweep.Unresolved):
        sweep.extract(data, "aspects[name=NOPE].id")


def test_sweep_classifies(key_path):
    def handler(request):
        p = request.url.path
        if p == "/api/dimensions/name/DIM1":
            return httpx.Response(200, json={"id": "dim-1", "name": "DIM1", "aspects": [{"name": "LEVEL5", "id": "asp-5"}]})
        if p == "/api/table":
            return httpx.Response(500, json={"code": 500, "message": "boom"})
        if p.startswith("/api/dimensions/id/dim-1/aspects"):
            return httpx.Response(404, json={"message": "nope"})
        if p == "/api/dimensions":
            return httpx.Response(200, json={"name": 7})
        return httpx.Response(200, json={})

    client = make(handler, key_path, suite="health")

    def fetch(service, op_id, path):
        return client.call(client.plan(service, op_id, path=path)).data

    results = sweep.run(client, sweep.Resolver(client.target, fetch), ["dimension", "lookup"])
    verdicts = {r.op.operation_id: r.verdict for r in results}
    assert verdicts["getAllIdAndNames"] == "known"            # lookup GET /table, open issue for this tenant
    assert any(v == "drift" for k, v in verdicts.items() if k.startswith("getAspect"))
    assert "getDimensionMetadata_1" in verdicts
    assert "reads sent" in sweep.summarize(results)
    assert all(c.method == "GET" or c.url.endswith("/oauth2/token") for c in client.http.calls)


def test_sweep_passes_documented_drift_and_expected_answers_only():
    """qa2 2026-11-27: differences catalog/verified-behavior.yaml documents pass with their id; new ones stay contract."""
    op = openapi.find("dimension", "getAspectMetadata")
    assert sweep.documented_drift(op, ["$.label.locale: expected object, got str"]) == "locale-fields-are-strings"
    assert sweep.documented_drift(op, ["$.label.locale: expected object, got str", "$.name: expected string, got int"]) is None
    assert sweep.documented_drift(openapi.find("conversion", "currencyList"), ["$: expected object, got list"]) is None  # ops-scoped
    get_1 = openapi.find("evaluation", "get_1")
    assert "EVAL-016011" in sweep.expected_answer(get_1, 404, '{"errorID":"EVAL-016011"}')
    assert sweep.expected_answer(get_1, 404, '{"errorID":"EVAL-999999"}') is None


def test_smoke_extra_sends_read_only_posts_and_negative_reads_and_accepts_documented_answers(key_path):
    """2026-12-09: `smoke_extra` of catalog/sweep.yaml (POST reads and negative reads) runs in sweep --smoke."""
    def handler(request):
        p = request.url.path
        if p.endswith("/nodes/search"):
            return httpx.Response(404, json={"errorID": "DIM-010006", "message": "no index"})  # documented for DIM1
        if p == "/api/dimensions/name/DIM1":
            return httpx.Response(200, json={"id": "dim-1", "name": "DIM1", "aspects": [{"name": "LEVEL5", "id": "asp-5"}]})
        return httpx.Response(200, json={})

    client = make(handler, key_path, suite="health")

    def fetch(service, op_id, path):
        return client.call(client.plan(service, op_id, path=path)).data

    keys = sweep.smoke_extra_keys()
    assert "dimension.searchAdvanced_5" in keys and "evaluation.getScaleMetadata" in keys
    results = sweep.run(client, sweep.Resolver(client.target, fetch), ["dimension"], operation="searchAdvanced_5", smoke=True)
    assert [(r.op.key, r.status, r.verdict) for r in results] == [("dimension.searchAdvanced_5", 404, "pass")]
    assert "documented answer" in results[0].detail
    assert any(c.method == "POST" and c.url.endswith("/nodes/search") for c in client.http.calls)


# ----------------------------------------------------------------------------- recipes

def _ok_server(fail_on=None):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        if fail_on and fail_on in request.url.path and request.method == "POST":
            return httpx.Response(500, json={"message": "fail"})
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.url.path.endswith("/values/batch") or request.url.path.endswith("/values/batch/v2"):
            n = len(json.loads(request.content)["batchItems"])
            vals = ["10", "20", "30"][:n] if n == 3 else ["30"]
            return httpx.Response(200, json={"itemResults": [{"elements": [{"name": "Element1", "value": v}]} for v in vals]})
        if request.url.path.endswith("/nodes/name/2"):
            return httpx.Response(200, json={"name": "2"})
        status = 201 if request.method == "POST" and request.url.path.endswith(("/dimensions", "/aspects", "/table", "/method")) else 200
        sent = json.loads(request.content) if request.content and request.content[:1] == b"{" else {}
        return httpx.Response(status, json={"id": f"id-{len(seen)}", "name": sent.get("name", "x")})  # a create echoes its name

    return handler, seen


def _unblocked(name):
    """The recipe without its `blocked` finding: the runner's cleanup semantics are tested against a mock."""
    return {k: v for k, v in recipe.load_recipe(name).items() if k != "blocked"}


def test_recipe_e2e_mini_live_cleans_up_in_reverse(key_path):
    handler, seen = _ok_server()
    client = make(handler, key_path, suite="e2e")
    run = recipe.RecipeRun(_unblocked("e2e-mini"), client, sweep.Resolver(client.target), live=True)
    run.run()
    assert recipe.passed(run), recipe.summarize(run)
    deletes = [p for m, p in seen if m == "DELETE"]
    assert deletes == [f"/api/method/name/{TAG}_PM", f"/api/table/name/{TAG}_L", f"/api/dimensions/name/{TAG}_D", f"/api/currency/id/{TAG}_C"]


def test_recipe_failure_still_cleans_up(key_path):
    handler, seen = _ok_server(fail_on="/method")
    client = make(handler, key_path, suite="e2e")
    run = recipe.RecipeRun(_unblocked("e2e-mini"), client, sweep.Resolver(client.target), live=True)
    run.run()
    assert not recipe.passed(run)
    deletes = [p for m, p in seen if m == "DELETE"]
    assert len(deletes) == 3 and f"/api/method/name/{TAG}_PM" not in deletes  # the method was never created
    assert all(TAG in p for p in deletes)


def test_failed_cleanup_is_reported_not_retried_by_a_later_run(key_path):
    """qa2 2026-11-27: DELETE /currency/id/<own currency> answered 500; a later run may not delete it on its own."""
    def handler(request):
        if request.method == "DELETE" and "/currency/" in request.url.path:
            return httpx.Response(500, json={"code": 500, "message": "logged (ID x)"})
        return ok(request)

    ok, _ = _ok_server()
    client = make(handler, key_path, suite="e2e")
    run = recipe.RecipeRun(_unblocked("e2e-mini"), client, sweep.Resolver(client.target), live=True)
    run.run()
    text = recipe.summarize(run)
    assert "3/4 cleanups ok" in text and f"leftovers --run-tag {TAG}" in text and "re-run the cleanup" not in text


def test_cleanup_without_an_http_answer_is_sent_once_more_on_a_new_connection(key_path):
    """qa2 2026-11-28 (QA202611280338RVQX): a cleanup DELETE got httpx ReadError and the run's own table stayed."""
    ok, seen = _ok_server()
    dropped = []

    def handler(request):
        if request.method == "DELETE" and request.url.path == f"/api/table/name/{TAG}_L" and not dropped:
            dropped.append(request.url.path)
            raise httpx.ReadError("connection closed while reading", request=request)
        if request.method == "POST" and request.url.path.endswith("/method") and not dropped:
            raise httpx.ReadError("no answer", request=request)  # a step (not a cleanup) is never sent twice
        return ok(request)

    client = make(handler, key_path, suite="e2e")
    run = recipe.RecipeRun(_unblocked("e2e-mini"), client, sweep.Resolver(client.target), live=True)
    run.run()
    cleanup = {r.step: r for r in run.results if r.cleanup}
    assert cleanup["cleanup create_lookup"].ok and "sent again on a new connection" in cleanup["cleanup create_lookup"].detail
    assert [p for m, p in seen if m == "DELETE"].count(f"/api/table/name/{TAG}_L") == 1 and dropped
    assert not [r for r in run.results if r.step == "create_method"][0].ok
    assert [p for m, p in seen if m == "POST" and p.endswith("/method")] == []


def test_recipes_dry_run_and_dataset_rules(capsys):
    for name in ("e2e-mini", "dataset1-functional", "negative-reads"):
        assert cli.main(["recipe", "run", name, "--realm", "qa2"], env={}) == 0, capsys.readouterr()
    capsys.readouterr()
    assert cli.main(["recipe", "run", "dataset1-functional", "--realm", "qa2", "--service-account", "smoke-test"], env={}) == 2
    assert cli.main(["recipe", "run", "e2e-mini", "--realm", "qa2", "--run-tag", TAG], env={}) == 2  # writers never reuse a tag
    assert "existing data" in capsys.readouterr().err
    assert cli.main(["recipe", "list"], env={}) == 0
    with pytest.raises(SystemExit):  # the security probes always use the tag their run creates
        cli.main(["security", "--realm", "qa2", "--operations", "--run-tag", TAG], env={})


def test_every_recipe_call_exists():
    assert coverage.recipe_operations()  # raises when a recipe names an unknown operation


# ----------------------------------------------------------------------------- security

def test_security_checks(key_path):
    def handler(request):
        auth = request.headers.get("authorization", "")
        if request.url.scheme == "http":
            return httpx.Response(301, headers={"location": "https://x"})
        if request.method == "TRACE":
            return httpx.Response(405)
        if not auth or not auth.startswith("Bearer " + "t" * 40):
            return httpx.Response(401)
        if "QA_SECURITY" in request.url.path or "%" in request.url.path or "etc" in request.url.path:
            return httpx.Response(404, json={"message": "not found"})
        return httpx.Response(200, json={}, headers={"Strict-Transport-Security": "max-age=1"})

    client = make(handler, key_path, suite="health")
    findings = security.run(client.target, client.http, client.tokens)
    fails = [f for f in findings if f.verdict == "fail"]
    # S4 cannot be told apart in this mock (all tokens are equal) -> it fails; everything else passes
    assert {f.check for f in fails} == {"S4 token of another service"}
    assert any(f.check == "S5 cross-tenant" and f.verdict == "skip" for f in findings)
    assert all(c.method in ("GET", "TRACE", "POST") for c in client.http.calls)
    assert not [c for c in client.http.calls if c.method == "POST" and not c.url.endswith("/oauth2/token")]


def test_security_refused_outside_safe(key_path):
    target = resolve_target("qa2", suite="health", env={})
    object.__setattr__(target, "tier", "preview")
    with pytest.raises(GuardError):
        security.run(target, Http(dry_run=True), TokenProvider(target, Http(dry_run=True), dry_run=True))


# ----------------------------------------------------------------------------- load

def test_stages_segments_and_capacity():
    st = load.build_stages(load.profile("b2bl3-10596"), rate=None, base=None, duration=None, start=1, ceiling=200)
    assert [s["target"] for s in st][1::2] == [29, 44, 65, 98, 106]
    soak = load.build_stages(load.profile("soak"), rate=5, base=None, duration="4h", start=1, ceiling=10)
    segs = load.segments(soak, "80m")
    assert all(load.total_seconds(s) <= 80 * 60 for s in segs) and sum(load.total_seconds(s) for s in segs) == load.total_seconds(soak)
    spike = load.build_stages(load.profile("spike"), rate=50, base=None, duration=None, start=1, ceiling=100)
    assert load.peak(spike) == 50 and spike[0]["target"] == 10
    with pytest.raises(GuardError, match="needs --rate"):
        load.build_stages(load.profile("load"), rate=None, base=None, duration=None, start=1, ceiling=10)


def test_load_plan_reads_only_and_no_token_in_command(tmp_path):
    target = resolve_target("qa2", suite="load", dataset="dataset1", env={})
    http = Http(dry_run=True)
    client = GenericClient(target, http, TokenProvider(target, http, dry_run=True), guard=DataGuard(TAG))
    plan = load.plan_load(client, "sanity", workload="evaluation-dataset1", rate=None, base=None, duration=None, testid=TAG)
    assert plan.targets and all("/values/batch" in v.url for t in plan.targets for v in t.variants)
    assert [t.key for t in plan.targets] == ["evaluation.getValues"] and len(plan.targets[0].variants) == 100  # one endpoint
    cmd = load.k6_command(plan, targets_file=tmp_path / "t.json", summary_file=tmp_path / "s.json", segment=plan.segments[0], realm="staging")
    assert not any("Bearer" in c or "RTPE_TOKEN" in c for c in cmd) and "--no-usage-report" in cmd
    with pytest.raises(GuardError, match="budget"):
        load.plan_load(client, "load", workload="evaluation-dataset1", rate=10_000, base=None, duration=None, testid=TAG)
    with pytest.raises(GuardError, match="Unknown workload"):
        load.build_targets(client, "nope")


def test_parse_summary_and_gate(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"metrics": {"http_req_duration": {"p(95)": 100, "p(99)": 300, "max": 900},
                                            "http_req_failed": {"value": 0.02}, "http_reqs": {"count": 100, "rate": 3.3},
                                            "rtpe_evaluation_duration": {"p(95)": 99, "p(99)": 299}}}))
    s = load.parse_summary(path)
    assert s["p99_ms"] == 300 and s["per_service"]["evaluation"]["p99_ms"] == 299
    plan = load.LoadPlan("sanity", "w", "evaluation", [{"target": 1, "duration": "30s"}], [[{"target": 1, "duration": "30s"}]], 10, [], 0.01, 200, TAG)
    ok, problems = load.gate(plan, [{**s, "segment": 1, "exit_code": 0}])
    assert not ok and any("error rate" in p for p in problems) and any("p99" in p for p in problems)


# ----------------------------------------------------------------------------- observe

def test_compare_gates():
    W = observe.WindowStats
    base = {"evaluation": {"p99_s": W(0.1, 0.2, 0.1), "rps": W(10, 12, 10), "r5xx": W(0, 0, 0), "restarts": W(5, 5, 5)}}
    cur = {"evaluation": {"p99_s": W(0.2, 0.3, 0.2), "rps": W(10, 12, 10), "r5xx": W(0.5, 1, 0.5), "throttle": W(0.01, 0.2, 0.01), "restarts": W(6, 7, 7)}}
    rows = observe.compare(base, cur)
    text = " ".join(rows[0]["problems"])
    assert "2.00x baseline" in text and "5xx" in text and "throttling" in text and "restarts" in text
    assert "Start the isolation at evaluation" in observe.format_comparison(rows, baseline="a", current="b")
    a, b = observe.parse_window("-26h/-24h", now=100000)
    assert b - a == 7200
    assert observe.render(catalog.load("observability")["queries"]["rps"], svc="lookup-service", ns="podpps", w="5m").count("podpps") == 1


# ----------------------------------------------------------------------------- executors

def test_k6_suite_plan_and_guards():
    t = resolve_target("qa2", suite="performance", env={})
    plan = executors.k6_suite_plan(t, "high-evaluate", live=False)
    assert plan.env["CLOUD"] == "pros" and plan.env["REALM"] == "staging" and plan.env["DRY_RUN"] == "true"
    assert "PRIVATE_KEY_PATH" not in plan.env and "PRIVATE_KEY_PATH" in plan.secret_env
    t1 = resolve_target("qa1", suite="performance", env={})
    assert executors.k6_suite_plan(t1, "high-evaluate", live=True, out_id=TAG).env == {
        **executors.k6_suite_plan(t1, "high-evaluate", live=True, out_id=TAG).env, "CLOUD": "conga", "REALM": "staging"}
    with pytest.raises(GuardError, match="EC account"):
        executors.k6_suite_plan(t, "heavy-create", live=False)
    with pytest.raises(GuardError, match="not allowed"):
        executors.k6_suite_plan(t, "health", live=False, extra={"ALLOW_HOST_OVERRIDE": "true"})
    ec = resolve_target("qa2", suite="heavy", service_account="rtpe-ec", env={})
    assert executors.k6_suite_plan(ec, "heavy-create", live=False).env["PROFILE"] == "heavy"


def test_playwright_accounts(monkeypatch):
    monkeypatch.setattr(executors, "playwright_installed", lambda: True)
    t = resolve_target("qa2", suite="smoke", env={})
    with pytest.raises(GuardError, match="only accepts"):
        executors.playwright_plan(t, "verify", code=TAG)
    ec = resolve_target("qa2", suite="heavy", service_account="rtpe-ec", env={})
    plan = executors.playwright_plan(ec, "verify", code=TAG)
    assert plan.env["REALM"] == "staging" and plan.env["SA_ID"].startswith("139327cd") and "PRIVATE_KEY" not in plan.env


# ----------------------------------------------------------------------------- preflight, report, pipeline, coverage

def test_preflight_verdicts(key_path):
    client = make(lambda r: httpx.Response(200, json={}), key_path, suite="health")
    verdict, stats = preflight.run(client, samples=2, control_samples=5, cov_max=10)
    assert verdict == "OK" and "Noise: OK" in preflight.summarize(verdict, stats, 10)
    client = make(lambda r: httpx.Response(503), key_path, suite="health")
    verdict, _ = preflight.run(client, samples=1, control_samples=3)
    assert verdict == "INCONCLUSIVE"


def test_preflight_keeps_the_connection_setup_out_of_the_noise_check(key_path, monkeypatch):
    """QA2026120118194E7V: the first request of each series opened a new connection (556 ms, then about 109 ms), which
    made the control's CoV 0.74. Each series now starts with one unmeasured warm-up request."""
    from dataclasses import replace

    client = make(lambda r: httpx.Response(200, json={}), key_path, suite="health")
    real, last = client.call, {"url": None}

    def call(planned, **kw):  # a new connection whenever the host or route changes: the first answer is slow
        res = real(planned, **kw)
        slow = planned.url != last["url"]
        last["url"] = planned.url
        return replace(res, elapsed_ms=556.0 if slow else 109.0)

    monkeypatch.setattr(client, "call", call)
    verdict, stats = preflight.run(client, samples=5, control_samples=20)
    control = stats[-1]
    assert verdict == "OK" and len(control.samples) == 20 and set(control.samples) == {109.0}


def test_report_is_redacted(tmp_path, monkeypatch):
    monkeypatch.setenv("RTPE_QA_ROOT", str(catalog.root()))
    monkeypatch.setattr(report, "runs_dir", lambda: tmp_path)
    target = resolve_target("qa2", suite="health", env={})
    path = report.write(TAG, "sweep", target, live=True, summary_text="x", data={"access_token": "secret-value", "n": 1}, ok=True)
    text = (tmp_path / TAG / "sweep.json").read_text()
    assert "secret-value" not in text and path.exists() and "Where: staging" in path.read_text()


def test_pipeline_template_parses():
    data = yaml.safe_load((catalog.root() / "pipelines" / "rtpe-qa-agent.yml").read_text())
    names = [p["name"] for p in data["parameters"]]
    assert {"TEST", "REALM", "LIVE", "PROFILE"} <= set(names)
    live = next(p for p in data["parameters"] if p["name"] == "LIVE")
    assert live["default"] is False
    allow_long = next(p for p in data["parameters"] if p["name"] == "ALLOW_LONG")
    assert allow_long["default"] is False  # user decision 2026-11-28: no long tests
    text = (catalog.root() / "pipelines" / "rtpe-qa-agent.yml").read_text()
    assert sorted(line.split(")")[0].strip() for line in text.splitlines() if "$(LONG_ARG)" in line) == ["k6-legacy", "k6-suite", "load", "test"]
    yaml.safe_load((catalog.root() / "pipelines" / "steps-setup.yml").read_text())
    # coordinator 2026-12-01: qa2usc is validated from the ADO agents' network (route-check and short read loads there)
    params = {p["name"]: p for p in data["parameters"]}
    assert {"route-check", "load-plan", "load"} <= set(params["TEST"]["values"])
    assert {"short", "baseline"} <= set(params["PROFILE"]["values"]) and params["RATE"]["default"] == "-"
    assert params["POOL"]["default"] == "azure-docker-amd64-v2" and "microsoft-hosted" in params["POOL"]["values"]
    route = next(line for line in text.splitlines() if "uv run rtpe-qa route-check" in line)
    assert "--record" not in route  # the agent's computer records it: rtpe-qa route-check --analyze <testid> --record


def test_coverage_columns(capsys):
    report_ = coverage.build_report()
    total_sweep = sum(r["sweep"] for r in report_["per_service"].values())
    assert total_sweep > 100
    assert cli.main(["coverage"], env={}) == 0
    assert "sweep" in capsys.readouterr().out


def test_cli_dry_runs(capsys, monkeypatch):
    monkeypatch.setattr(executors, "playwright_installed", lambda: True)  # node_modules may be missing on this machine
    assert cli.main(["sweep", "--realm", "qa2", "--service", "evaluation"], env={}) == 0
    assert "reads planned" in capsys.readouterr().out
    assert cli.main(["security", "--realm", "qa2"], env={}) == 0
    assert cli.main(["load", "--realm", "qa2", "--profile", "b2bl3-10596"], env={}) == 0
    out = capsys.readouterr().out
    assert "29, 44, 65, 98, 106 rps" in out and '"target":6360' in out  # k6 gets whole requests per minute
    assert cli.main(["preflight", "--realm", "qa1"], env={}) == 0
    assert cli.main(["k6-suite", "high-evaluate", "--realm", "qa2"], env={}) == 0
    assert cli.main(["playwright", "verify", "--realm", "qa2", "--service-account", "rtpe-ec"], env={}) == 0
    assert cli.main(["example", "evaluation", "add"], env={}) == 0
    assert cli.main(["load", "--realm", "us1s1", "--profile", "sanity", "--workload", "metadata-reads"], env={"ALLOW_PROD": "true"}) == 2
    capsys.readouterr()
    argv = ["security", "--realm", "qa2", "--operations", "--service", "dimension", "--match", "^updateAttributeValue"]
    assert cli.main(argv, env={}) == 0
    assert "24 operations whose operationId matches" in capsys.readouterr().out
    assert cli.main(["security", "--realm", "qa2", "--match", "^update"], env={}) == 2  # --match selects for --operations


def test_browser_mode_queries_and_parse():
    from urllib.parse import quote

    services = ["evaluation", "lookup", "uom", "prontoui"]
    pieces = observe.combined_queries("staging", "PODPPS", services, 7200)
    assert len(pieces) >= 2 and all(len(quote(p)) <= 3500 for p in pieces)
    assert "uom-management-service" in pieces[0] and 'namespace="podpps"' in pieces[0]
    url = observe.query_url("staging", pieces[0], 1795139027)
    assert url.startswith("https://grafana.proscloud.com/api/datasources/proxy/uid/") and url.endswith("time=1795139027")
    assert observe.query_url("qa1s1", pieces[0], 1).startswith("https://prometheus.qa1s1.congacloud.com/api/v1/query")
    r = lambda m, svc, v: {"metric": {"m": m, "svc": svc}, "value": [0, str(v)]}  # noqa: E731
    base = [{"data": {"result": [r("p99_s:avg", "evaluation-service", 0.1), r("rps:avg", "evaluation-service", 3),
                                 r("p99_s:avg", "conversion-service", 0.06), r("rps:avg", "conversion-service", 0)]}}]
    cur = [{"data": {"result": [r("p99_s:avg", "evaluation-service", 0.3), r("rps:avg", "evaluation-service", 3)]}},
           {"data": {"result": [r("p99_s:avg", "conversion-service", 0.24), r("rps:avg", "conversion-service", 0)]}}]
    rows = {x["service"]: x for x in observe.compare(observe.parse_combined(base, ["evaluation", "conversion"]),
                                                      observe.parse_combined(cur, ["evaluation", "conversion"]))}
    assert rows["evaluation"]["problems"] and rows["conversion"]["idle"] and not rows["conversion"]["problems"]
    assert observe.parse_window("26h..24h", now=100000) == (100000 - 26 * 3600, 100000 - 24 * 3600)


class RecordedProm:
    """query_range answers in the shapes qa1s1's Prometheus returned on 2026-12-01 for QA202611302136GQYP (values per 30 s
    step; the day before is quiet). `rates` overrides the request rates per window (quiet, load)."""

    def __init__(self, rates=((1.0, 1.06, 1.03), (30.4, 30.7, 30.6)), requests=True):
        self.rates, self.requests, self.queries = rates, requests, []

    def range(self, query, start, end, step):
        from datetime import datetime, timezone

        self.queries.append(query)
        quiet = end < datetime(2026, 11, 30, tzinfo=timezone.utc).timestamp()
        if "requests_count" in query:
            if not self.requests:
                return []
            values = self.rates[0] if quiet else self.rates[1]
        elif 'quantile="0.99"' in query:
            values = (0.004, 0.004) if quiet else (0.24, 0.26)
        elif 'quantile="0.95"' in query:
            values = (0.003,) if quiet else (0.14,)
        elif "cpu_usage" in query:
            values = (0.18,) if quiet else (0.95,)
        elif "restarts" in query:
            values = (3.0,)
        elif "count by (pod)" in query:
            values = (6.0,)
        else:  # 5xx, throttling, memory
            values = (0.0,)
        return [{"metric": {}, "values": [[start + 30 * i, str(v)] for i, v in enumerate(values)]}]


def _load_report(folder, service, requests, rps, *, when="2026-11-30T21:41:05+00:00", unexpected=0.0, http_5xx=None):
    folder.mkdir(parents=True, exist_ok=True)
    summary = {"requests": requests, "rps": rps, "p95_ms": 143, "p99_ms": 241, "unexpected_rate": unexpected}
    if http_5xx is not None:
        summary["http_5xx"] = http_5xx
    report_ = {"testid": folder.name, "kind": "load-short", "live": True, "when_utc": when, "where": {"namespace": "PODPPS"},
               "data": {"workload": f"reads-{service}-dataset1", "profile": "short", "summaries": [summary],
                        "endpoints": [{"key": f"{service}.a", "source": "dataset", "accept": "2xx"},
                                      {"key": f"{service}.b", "source": "negative", "accept": "404"}]}}
    (folder / "load-short.json").write_text(json.dumps(report_), encoding="utf-8")
    (folder / "targets.json").write_text("[]", encoding="utf-8")  # k6's endpoint list: not a report


def test_compare_run_reads_the_cluster_that_serves_the_agent_and_matches_the_client_rate(tmp_path, monkeypatch):
    """qa2 2026-12-01: the agent's requests to the staging hosts are served by the qa1s1 cluster (podppss1); the
    PrometheusAKSQA2 pods never saw them, and it scrapes each pod twice. A run's server-side increase in requests must match
    what k6 sent; a rate under the baseline's noise, or a service without request metrics, says so."""
    monkeypatch.setattr(report, "runs_dir", lambda: tmp_path)
    from rtpe_qa import routing

    monkeypatch.delenv("TF_BUILD", raising=False)
    monkeypatch.setattr(routing, "_entrances", lambda origin_: {"staging/PODPPS": {"cluster": "qa1s1", "namespace": "podppss1",
                                                                                 "verified_utc": "2026-12-01"}}
                        if origin_ == "local" else {})
    assert observe.serving_realm("staging") == "qa1s1" and observe.serving_realm("staging", "staging") == "staging"
    assert observe.serving_namespace("staging", "PODPPS") == "podppss1"
    with pytest.raises(observe.PromError):
        observe.serving_realm("staging", "nowhere")
    queries = catalog.load("observability")["queries"]
    assert all("max by (pod)" in queries[m] for m in ("rps", "r5xx")) and "max by (pod, container)" in queries["restarts"]

    _load_report(tmp_path / "QA202611302136GQYP", "evaluation", 8279, 27.6)
    (window,) = observe.run_windows("QA202611302136GQYP")
    assert window.service == "evaluation" and round(window.end - window.start) == 300
    assert window.client["http_5xx"] == 0 and "no endpoint accepts a 5xx" in window.client["http_5xx_source"]
    prom = RecordedProm()
    result = observe.compare_run(prom, "qa1s1", window)
    assert result["verdict"] == "match" and result["namespace"] == "podppss1" and not result["problems"]
    assert 29 < result["server"]["rps_delta"] < 30 and result["server"]["current_p99_ms"] == 250
    assert all('namespace="podppss1"' in q for q in prom.queries)
    assert result["baseline_utc"][0].startswith("2026-11-29T21:36") and "match" in observe.format_run(result)

    _load_report(tmp_path / "QA202611302124C3V6", "lookup", 299, 1.0, unexpected=0.01)
    (low,) = observe.run_windows("QA202611302124C3V6")
    assert low.client["http_5xx"] is None  # an older k6 summary with unexpected answers: 5xx unknown client-side
    noisy = observe.compare_run(RecordedProm(rates=((0.2, 1.9, 0.1, 2.2), (1.5, 1.4))), "qa1s1", low)
    assert noisy["verdict"].startswith("inside the noise")
    _load_report(tmp_path / "QA202611302119EHY1", "uom", 300, 1.0, http_5xx=0)
    (uom,) = observe.run_windows("QA202611302119EHY1")
    assert observe.compare_run(RecordedProm(requests=False), "qa1s1", uom)["verdict"].startswith("no server-side request metric")
    observe.write_run(result)
    assert json.loads((tmp_path / "QA202611302136GQYP" / "compare-server.json").read_text(encoding="utf-8"))["entries"][0]["verdict"] == "match"

    summary = tmp_path / "summary.json"
    summary.write_text(json.dumps({"metrics": {"http_reqs": {"count": 10, "rate": 1.0}, "rtpe_http_5xx": {"count": 2}}}), encoding="utf-8")
    assert load.parse_summary(summary)["http_5xx"] == 2



def test_a_write_that_answered_2xx_gets_its_cleanup_even_when_the_expectation_failed(key_path):
    """qa2 2026-11-28: a credential create answered 201 where 200 was expected; the object existed without a cleanup."""
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(201, json={"id": "t1", "name": f"{TAG}_L"})
        return httpx.Response(204)

    data = {"name": "t", "suite": "functional", "writes": True, "keep_going": True,
            "steps": [{"id": "create_table", "call": "lookup.createTableMetadata",
                       "body": {"name": f"{TAG}_L", "columns": [{"name": "col1", "dataType": "DECIMAL"}]},
                       "expect": {"status": [200]},
                       "cleanup": {"call": "lookup.deleteTableMetadataByName", "path": {"table-name": f"{TAG}_L"},
                                   "expect": {"status": [204, 404]}}}]}
    client = make(handler, key_path, suite="functional")
    run = recipe.RecipeRun(data, client, sweep.Resolver(client.target), live=True)
    run.run()
    assert not recipe.passed(run)  # the expectation failed...
    assert ("DELETE", f"/api/table/name/{TAG}_L") in seen  # ...and the object it may have created is cleaned up
