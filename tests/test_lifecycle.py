"""Lifecycle recipes, exclusion policy and per-operation security probes (milestone 2). No network."""

import json
import re

import yaml
import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rtpe_qa import cli, coverage, lifecycle, openapi, policy, recipe, security, sweep
from rtpe_qa.auth import TokenProvider
from rtpe_qa.generic import GenericClient
from rtpe_qa.http import Http
from rtpe_qa.protected import DataGuard
from rtpe_qa.target import resolve_target

TAG = "QA202611271200ABCD"
TOKEN = "t" * 40


@pytest.fixture()
def key_path(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "privatekey.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(path)


def _dry_client(suite, account=None):
    target = resolve_target("qa2", suite=suite, service_account=account, env={})
    http = Http(dry_run=True)
    return GenericClient(target, http, TokenProvider(target, http, dry_run=True), guard=DataGuard(TAG))


def _live_client(handler, key_path, suite="functional"):
    target = resolve_target("qa2", suite=suite, env={})

    def wrapped(request):
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        return handler(request)

    http = Http(dry_run=False, transport=httpx.MockTransport(wrapped))
    return GenericClient(target, http, TokenProvider(target, http, dry_run=False, key_path=key_path), guard=DataGuard(TAG))


# ----------------------------------------------------------------------------- generated recipes

def test_generated_recipes_match_the_model():
    assert lifecycle.write(check=True) == [], "run: rtpe-qa recipe generate"


@pytest.mark.parametrize("name", sorted(lifecycle.model()["lifecycles"]))
def test_every_lifecycle_recipe_passes_the_guards(name):
    data = recipe.load_recipe(f"{lifecycle.PREFIX}{name}")
    client = _dry_client(data["suite"], "rtpe-ec" if data["suite"] == "heavy" else None)
    run = recipe.RecipeRun(data, client, sweep.Resolver(client.target), live=False)
    run.run()
    assert recipe.passed(run), recipe.summarize(run)
    assert data["writes"] and data["keep_going"] and run.cleanups == []  # every cleanup was planned too


LOOKUP_FIXTURE = ("lookup-tables", "lookup-records", "lookup-links", "prontoui-gateway", "evaluation-methods")


def test_lookup_fixture_prices_in_an_existing_dataset_currency_and_writes_no_currency(capsys):
    """qa2 2026-11-27: DELETE /currency/id answers 500 and the currency stays (conversion-delete-currency-500). User
    decision: create no more currencies; the lookup fixture prices its records in an existing currency of the account's
    dataset, as a value only (read-only): dataset1's CURR1 by default, USD with company-p (CompanyP lifecycles,
    user 2026-11-27)."""
    from rtpe_qa.protected import ProtectedDataError

    users = sorted(n for n, s in lifecycle.model()["lifecycles"].items() if s.get("fixture") == "lookup")
    assert users == sorted(LOOKUP_FIXTURE)
    for name in LOOKUP_FIXTURE:
        data = recipe.load_recipe(f"{lifecycle.PREFIX}{name}")
        calls = [c["call"] for c in lifecycle._all_calls(data["steps"])]
        currency_writes = [c for c in calls if c.startswith("conversion.") and openapi.classify(openapi.find(*c.split(".", 1))) != "read"]
        assert data["dataset"] == "dataset1" and not currency_writes, (name, currency_writes)
        assert recipe.recipe_datasets(data) == ["dataset1", "companyp-default"]
        assert recipe.dataset_for(data) == "dataset1" and recipe.dataset_for(data, "company-p") == "companyp-default"
        for account, currency in ((None, "CURR1"), ("company-p", "USD")):
            client = _dry_client(data["suite"], account)
            run = recipe.RecipeRun(data, client, sweep.Resolver(client.target), live=False)
            run.start()
            assert run.context["C"] == currency, (name, account)
    for currency in ("CURR1", "USD"):
        client = _dry_client("functional")
        with pytest.raises(ProtectedDataError, match="cataloged dataset"):
            client.plan("conversion", "deleteCurrency", path={"id": currency})
        with pytest.raises(ProtectedDataError):
            client.plan("conversion", "upsertCurrencyOne", body={"id": currency, "label": {"locale": "en-US", "value": currency}})
    assert cli.main(["recipe", "run", "lifecycle-lookup-tables", "--realm", "qa2", "--service-account", "company-p"], env={}) == 0
    assert "tenant           : bdd00000-0000-0000-0000-bdd000000000" in capsys.readouterr().out
    assert cli.main(["recipe", "run", "lifecycle-lookup-tables", "--realm", "qa2", "--service-account", "smoke-test"], env={}) == 2
    assert "not valid for this realm/suite/dataset" in capsys.readouterr().err  # holds neither dataset


def test_account_gap_refuses_the_gap_accounts_live_before_sending_anything(key_path, monkeypatch, capsys):
    """qa2 2026-11-28: control-developers and rtpe-ec answer 403 CONV-000403 on unit-category writes, company-p 200
    (verified-behavior conversion-unit-category-account-gap): an account gap, not a product finding."""
    def refuse(*args, **kwargs):
        raise AssertionError("a refused run must not send anything")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    data = recipe.load_recipe("lifecycle-conversion-units")
    assert recipe.account_gap(data, "company-p") is None
    for account in ("control-developers", "rtpe-ec"):
        assert "403 CONV-000403" in recipe.account_gap(data, account) and "company-p" in recipe.account_gap(data, account)
    env = {"PRIVATE_KEY_PATH": key_path}
    for argv in ([], ["--service-account", "rtpe-ec"]):
        assert cli.main(["recipe", "run", "lifecycle-conversion-units", "--realm", "qa2", "--live", *argv], env=env) == 2
        assert "account gap" in capsys.readouterr().err
    assert cli.main(["recipe", "run", "lifecycle-conversion-units", "--realm", "qa2"], env={}) == 0  # dry run: shown, not sent
    assert "ACCOUNT GAP (refused live)" in capsys.readouterr().out
    assert "runs with company-p" in coverage.asset("recipe:lifecycle-conversion-units").account_gap


def test_companyp_tests_read_only_protected_objects_and_never_evaluate_in_the_sweep():
    """User 2026-11-27: read-only tests on companyp-default; its protection covers every object they read."""
    from rtpe_qa import catalog
    from rtpe_qa.protected import ProtectedDataError, protected_match

    static = catalog.load("sweep")["datasets"]["companyp-default"]["static"]
    smoke = recipe.load_recipe("companyp-smoke")
    names = {"dimension": {static["dimName"]} | {k["dimName"] for k in smoke["vars"]["ITEM"]},
             "lookup": {static["table-name"]},
             "pricing_method": {static["method-name"]} | {f"EvaluationService-{m}Traffic" for m in smoke["steps"][0]["for_each"]["m"]},
             "currency": {static["currency"], static["id"]}}
    guard = DataGuard(TAG)
    for kind, values in names.items():
        for name in values:
            assert protected_match(kind, name), (kind, name)
            with pytest.raises(ProtectedDataError, match="cataloged dataset"):
                guard.check_write(kind, name)
    client = _dry_client(smoke["suite"], "company-p")
    run = recipe.RecipeRun(smoke, client, sweep.Resolver(client.target), live=False)
    run.run()
    assert not smoke["writes"] and recipe.passed(run) and all(r.url.endswith(", read]") for r in run.results)
    assert sum(r.call == "evaluation.getValues" for r in run.results) == 3  # one batch per method, nothing more
    planned = {op.operation_id: (call, why) for op, call, why in sweep.plan(client, sweep.Resolver(client.target),
                                                                           ["dimension", "lookup", "evaluation"])}
    assert planned["getDimensionMetadata_1"][0].url.endswith("/dimensions/name/Product")
    assert planned["getTableMetadataByName"][0].url.endswith("/table/name/Lookup-1")
    assert planned["getByName"][0].url.endswith("/method/name/EvaluationService-HighTraffic")
    assert planned["getValue"][0] is None and "unresolved" in planned["getValue"][1]  # the sweep never evaluates them
    gateway = sweep.plan(client, sweep.Resolver(client.target), ["prontoui"])  # account gap in qa2: nothing is planned
    assert gateway and all(call is None for _op, call, _why in gateway) and any("account gap" in why for _op, _c, why in gateway)
    data = recipe.load_recipe("lifecycle-prontoui-gateway")
    assert "may not call prontoui" in recipe.account_gap(data, client.target.service_account)
    assert recipe.account_gap(data, resolve_target("qa1", suite="functional", service_account="company-p", env={}).service_account) is None
    from rtpe_qa import leftovers

    assert not [p for p, _ in leftovers.plan(client, TAG) if p.operation.service == "prontoui"]  # nothing it cannot call
    assert [p for p, _ in leftovers.plan(_dry_client("health"), TAG) if p.operation.service == "prontoui"]


def test_recipes_blocked_by_a_finding_are_counted_but_never_sent_live(capsys):
    from rtpe_qa import coverage, manifests
    from rtpe_qa.target import GuardError

    # unblocked_for (reproduction 2026-11-28; currency codes: user decision 2026-11-30): runnable only with rtpe-ec in
    # qa2, still blocked for every other account
    for rid in ("recipe:lifecycle-conversion-currencies", "recipe:e2e-mini", "recipe:lifecycle-conversion-currency-codes"):
        a = coverage.asset(rid)
        assert a.blocked is None and "runs only with rtpe-ec (staging)" in (a.account_gap or ""), rid
    assert not manifests.executor_blocked("recipe", "lifecycle-conversion-currency-codes#upsertCurrencyCode")
    assert not manifests.executor_blocked("recipe", "e2e-mini#create_currency")
    assert cli.main(["recipe", "run", "lifecycle-conversion-currency-codes", "--realm", "qa2", "--live"], env={}) == 2
    assert "is blocked" in capsys.readouterr().err  # each run leaves a permanent code: rtpe-ec only
    assert cli.main(["recipe", "run", "lifecycle-conversion-currencies", "--realm", "qa2", "--live"], env={}) == 2
    assert "is blocked" in capsys.readouterr().err  # the default account (control-developers) is not in unblocked_for
    assert cli.main(["recipe", "run", "lifecycle-conversion-currencies", "--realm", "qa1", "--live"], env={}) == 2
    assert "is blocked" in capsys.readouterr().err  # qa1 shares qa2's data: Control Developers kept 2 currencies
    assert cli.main(["recipe", "run", "lifecycle-conversion-currencies", "--realm", "qa2"], env={}) == 0  # dry run plans
    assert "BLOCKED (never sent live)" in capsys.readouterr().out
    data = recipe.load_recipe("e2e-mini")
    client = _dry_client(data["suite"])
    with pytest.raises(GuardError, match="is blocked"):  # any entry point, not only the CLI
        recipe.RecipeRun(data, client, sweep.Resolver(client.target), live=True).start()


def test_lifecycles_never_send_excluded_operations_and_cover_dimension():
    generated = lifecycle.build_all()
    sent = {key for g in generated.values() for key in g.ops}
    assert not sent & set(policy.excluded())
    for g in generated.values():
        if g.recipe["suite"] != "heavy":  # tenant-wide behavior (indexing, versions, /configure) only with an EC account
            assert not [k for k in g.ops if openapi.is_disruptive(openapi.find(*k.split(".", 1)))], g.name
    assert "dimension" not in lifecycle.unhandled(generated)


def test_generator_expands_variants_siblings_and_reads(monkeypatch):
    model = {
        "fixtures": {},
        "lifecycles": {"t": {
            "service": "lookup", "suite": "functional", "description": "test",
            "vars": {"K": "${tag}_K"},
            "bind": {"linkID": "${link_id}", "linkName": "${K}"},
            "families": [
                {"match": "^updateLinkBy(ID|Name)$", "body": {"tableID": "T{n}"},
                 "steps": [{}, {"sibling": {"method": "GET", "path": "{parent}"}, "expect": {"status": [200]}}],
                 "cleanup": {"sibling": {"method": "DELETE", "path": "{parent}"}, "expect": {"status": [204, 404]}}},
                {"reads": "here"},
                {"steps": [{"id": "last", "call": "lookup.getLinkByName", "path": {"linkName": "${K}"}}]},
                {"match": "^retrieveRecord", "path": "^/table/id/"},  # table-id/scope not bound: reported, not generated
            ],
            "reads": True, "scope": "^/link"}},
    }
    monkeypatch.setattr(lifecycle, "model", lambda: model)
    g = lifecycle.build("t")
    calls = [s["call"] for s in g.recipe["steps"]]
    assert calls == ["lookup.updateLinkByID", "lookup.getLinkByID", "lookup.updateLinkByName", "lookup.getLinkByName",
                     "lookup.getLinkByName"]  # reads: nothing left in scope; the literal step stays last
    first = g.recipe["steps"][0]
    assert first["body"] == {"tableID": "T1"} and first["cleanup"]["call"] == "lookup.deleteLinkByID"
    assert g.recipe["steps"][2]["body"] == {"tableID": "T2"} and g.recipe["steps"][2]["cleanup"]["call"] == "lookup.deleteLinkByName"
    assert any("retrieveRecord_1" in s and "unbound" in s for s in g.skipped)
    with pytest.raises(lifecycle.LifecycleError, match="excluded"):
        model["lifecycles"]["t"]["families"] = [{"steps": [{"call": "lookup.truncateTable", "path": {}}]}]
        lifecycle.build("t")


# ----------------------------------------------------------------------------- recipe runner

def test_keep_going_captures_and_cleanups(key_path):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path.endswith("/link"):
            return httpx.Response(201, json={"data": {"id": "x"}})  # no top-level id: the capture fails
        if request.url.path.endswith("/name/missing"):
            return httpx.Response(404)
        return httpx.Response(200 if request.method == "GET" else 204, json=[{"id": "L1"}])

    data = {
        "name": "t", "suite": "functional", "writes": True, "keep_going": True,
        "steps": [
            {"id": "create", "call": "lookup.create", "body": {"name": "${tag}_K", "tableID": "t"}, "expect": {"status": [201]},
             "capture": {"link_id": "id"}, "cleanup": {"call": "lookup.deleteLinkByName", "path": {"linkName": "${tag}_K"}}},
            {"id": "soft", "call": "lookup.getLinkByName", "path": {"linkName": "missing"}, "expect": {"status": [200]}},
            {"id": "alt", "call": "lookup.getLinkByName", "path": {"linkName": "${tag}_K"}, "capture": {"v": ["id", "[0].id"]}},
            {"id": "templated", "call": "lookup.getLinkByName", "path": {"linkName": "${tag}_K"},
             "expect": {"status": [200], "json": [{"path": "[0].id", "equals": "${v}"}]}},
            {"id": "hard", "call": "lookup.getLinkByName", "path": {"linkName": "missing"}, "critical": True},
            {"id": "never", "call": "lookup.getLinkByName", "path": {"linkName": "${tag}_K"}},
        ],
    }
    client = _live_client(handler, key_path)
    run = recipe.RecipeRun(data, client, sweep.Resolver(client.target), live=True)
    run.run()
    by = {r.step: r for r in run.results}
    assert not by["create"].ok and "capture link_id" in by["create"].detail  # created, but the step failed
    assert not by["soft"].ok and by["alt"].ok and run.context["v"] == "L1" and by["templated"].ok
    assert not by["hard"].ok and "never" not in by  # a critical failure stops the run
    assert seen[-1] == ("DELETE", f"/api/link/name/{TAG}_K")  # the created object is still cleaned up


# ----------------------------------------------------------------------------- policy and matrix

def test_exclusion_categories():
    def why(service, op_id):
        return (policy.exclusion(openapi.find(service, op_id)) or (None,))[0]

    assert why("lookup", "truncateTable") == "forbidden"
    assert why("uom", "listUom") == "not served"
    assert why("dimension", "getVersion") == "not served"
    assert why("conversion", "putProductDim") == "tenant-wide"
    assert why("dimension", "upsertIndexv2") == "tenant-wide"
    assert why("dimension", "createDimension") is None and why("dimension", "upsertDimensionIndexV2_1") is None
    planned = sweep.plan(_dry_client("health"), sweep.Resolver(_dry_client("health").target), ["uom"], operation="listUom")
    assert planned[0][1] is None and "not served" in planned[0][2]


def test_matrix_counts_eligible_operations_and_lists_exclusions():
    m = coverage.build_matrix()
    for service, row in m["summary"].items():
        excluded = [o for o in m["operations"].values() if o["service"] == service and o["excluded"]]
        assert row["excluded"] == len(excluded) and row["eligible"] == row["total"] - row["excluded"]
        assert all(v["covered"] <= row["eligible"] for v in row["columns"].values())
    assert sum(r["excluded"] for r in m["summary"].values()) == len(policy.excluded())
    assert not any("truncate" in g for g in m["gaps"])
    text = coverage.matrix_markdown(m)
    assert "## Excluded by rule" in text and "truncateTable" in text.split("## Excluded by rule")[1].split("## Executors")[0]


# ----------------------------------------------------------------------------- per-operation security probes

def test_operation_probes_cover_every_eligible_operation_with_tagged_values():
    client = _dry_client("health")
    planned = security.plan_operation_probes(client)
    assert len(planned) == len(openapi.load_operations()) - len(policy.excluded())
    assert all(p is not None and p.probe for _, p, _ in planned)
    body = security.probe_request(openapi.find("conversion", "upsert"), TAG)["body"]
    strings = [v for v in json.dumps(body).split('"') if v and v.isupper() and v.startswith("QA")]
    assert strings and all(TAG in s for s in strings)
    for op, _, _ in planned:  # every body can be sent: JSON (spec examples hold YAML dates, live run 2026-11-27) or text
        sent = security.probe_request(op, TAG).get("body")
        assert sent is None or isinstance(sent, str) or json.dumps(sent), op.key
    record = security.probe_request(openapi.find("lookup", "createRecord"), TAG)["body"]
    assert record["start"] == f"{TAG}_SEC"


def test_operation_probes_send_well_formed_route_values():
    """qa2 2026-11-27: a plain name where the route expects a UUID or `nameKey;D=node` answers 404 before auth."""
    import uuid

    from rtpe_qa.protected import probe_uuid

    name, pid = f"{TAG}_SEC", probe_uuid(TAG)
    assert security.probe_request(openapi.find("dimension", "deleteAspect"), TAG)["path"] == {"dimID": pid, "aspectID": pid}
    assert uuid.UUID(pid).version == 5
    exact = security.probe_request(openapi.find("lookup", "retrieveExactRecord_2"), TAG)["path"]
    assert exact == {"table-name": name, "columnSpec": "data", "scope": f"nameKey;{name}={name}", "accessLevel": f"exact;{pid}={pid}"}
    assert security.probe_request(openapi.find("prontoui", "getRecordByNameKey"), TAG)["path"]["columnSpec"] == f"nameKey;{name}={name}"
    assert security.probe_request(openapi.find("evaluation", "getValue"), TAG)["path"]["key"] == f"key;{name}={name}"
    attr = openapi.find("dimension", "updateAttributeValue_23")  # spec: text/plain; the service answers 415 to it
    assert openapi.request_media(attr) == "application/json" and isinstance(security.probe_request(attr, TAG)["body"], dict)
    fixed = {"data", "name", "values"}
    for op in security.probe_operations():
        req = security.probe_request(op, TAG)
        for value in list(req["path"].values()) + list(req["query"].values()):
            assert TAG in value or pid in value or value in fixed, (op.key, value)


def test_operation_probes_live_never_send_a_valid_token(key_path):
    seen = []

    def handler(request):
        seen.append(request.headers.get("authorization"))
        auth = request.headers.get("authorization") or ""
        if request.method == "DELETE" and auth == f"Bearer {TOKEN}":
            return httpx.Response(204)  # broken auth on a delete: reported as a fail
        return httpx.Response(401)

    client = _live_client(handler, key_path, suite="health")
    findings = security.run_operation_probes(client.target, client, client.tokens, ["lookup"], "deleteLinkByName")
    assert [f.check for f in findings] == list(security.AUTH_PROBES)
    assert [f.verdict for f in findings[:3]] == ["pass", "pass", "pass"]
    assert findings[3].verdict == "fail" and "run tag" in findings[3].detail  # the mock accepts any issued token
    assert f"Bearer {TOKEN}" not in seen[:3]
    assert cli.main(["security", "--realm", "qa2", "--operations", "--service", "uom"], env={}) == 0


def test_operation_probes_grade_verified_public_routes_and_retry_what_did_not_pass(key_path, tmp_path, monkeypatch, capsys):
    from rtpe_qa import report

    client = _live_client(lambda request: httpx.Response(200, text="pong"), key_path, suite="health")
    findings = security.run_operation_probes(client.target, client, client.tokens, ["evaluation"], "ping")
    assert [f.verdict for f in findings] == ["pass"] * 4 and "evaluation-ping-public" in findings[0].detail
    other = security.run_operation_probes(client.target, client, client.tokens, ["evaluation"], "getFunctions")
    assert {f.verdict for f in other} == {"fail"}  # 200 without a valid token elsewhere stays a fail

    monkeypatch.setattr(report, "runs_dir", lambda: tmp_path)
    (tmp_path / "QA202611271200PREV").mkdir()
    (tmp_path / "QA202611271200PREV" / "security-operations.json").write_text(json.dumps({"data": [
        {"check": "S1 no token", "service": "evaluation.ping", "verdict": "fail", "detail": "HTTP 200"},
        {"check": "S1 no token", "service": "evaluation.getFunctions", "verdict": "pass", "detail": "HTTP 401"}]}))
    assert cli.main(["security", "--realm", "qa2", "--operations", "--retry-from", "QA202611271200PREV"], env={}) == 0
    out = capsys.readouterr().out
    assert "1 operations that did not pass" in out and re.search(r"evaluation\s+1 operations", out)
    assert cli.main(["security", "--realm", "qa2", "--operations", "--retry-from", "../x"], env={}) != 0
    assert "invalid test id" in capsys.readouterr().err


# ----------------------------------------------------------------------------- leftover checks (read-only)

def test_leftover_checks_only_read_and_report_tagged_objects(key_path):
    from rtpe_qa import leftovers

    names = leftovers.candidate_names(TAG)
    assert {f"{TAG}_L", f"{TAG}_L2", f"{TAG}_SEC"} <= names["lookup.getTableMetadataByName"]
    assert f"{TAG}_UD" in names["prontoui.getUserData"] and f"{TAG}_K" in names["lookup.getLinkByName"]
    assert {f"{TAG}_U2", f"{TAG}_BASE"} <= names["uom.GetUomById"] and f"{TAG}_CAT" in names["uom.GetUomCategoryById"]
    assert {f"{TAG}_D", f"{TAG}_H", f"{TAG}_D_R19"} <= names["dimension.getDimensionMetadata_1"]
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        if request.url.path.endswith("/api/dimensions"):
            return httpx.Response(200, json=[{"name": f"{TAG}_D", "id": "d1"}, {"name": "DIM1", "id": "d2"}])
        if request.url.path.endswith("/api/table"):
            return httpx.Response(500, json={"message": "error processing your request"})
        if request.url.path.endswith("/currency/code"):  # a code names its currency, which may be deleted already
            return httpx.Response(200, json=[{"code": f"{TAG}_K", "currency": f"{TAG}_C1",
                                              "labels": [{"locale": "und", "value": f"{TAG}_C1"}]}])
        if request.url.path.endswith(f"/table/name/{TAG}_L"):
            return httpx.Response(200, json={"id": "t1", "name": f"{TAG}_L"})
        if request.method == "GET" and "/name/" in request.url.path or "/user/data/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, json=[])

    client = _live_client(handler, key_path, suite="health")
    checks = leftovers.run(client, TAG)
    found = sorted({s for c in checks for s in c.found})
    assert found == [f"{TAG}_D", f"{TAG}_K", f"{TAG}_L"]  # the code, not the currency it names
    assert {c.call: c.verdict for c in checks}["lookup.getAllIdAndNames"] == "known"
    assert all(method == "GET" for method, path in seen if "oauth2" not in path)
    text = leftovers.summarize(checks, TAG)
    assert "DIM1" not in text and "left in place" in text
    assert cli.main(["leftovers", "--realm", "qa2", "--run-tag", TAG], env={}) == 0  # dry run


def test_a_currency_code_run_leaves_one_accepted_permanent_code(tmp_path, monkeypatch):
    """User decision 2026-11-30: lifecycle conversion-currency-codes runs on RTPE-EC (rtpe-ec, qa2) and each run leaves
    exactly one permanent code. The leftover check accepts <tag>_K only when that run's own live report records the
    code's 2xx create with the same account and realm; anything else it finds stays a leftover."""
    from rtpe_qa import leftovers, recipe as rec, report

    monkeypatch.setattr(report, "runs_dir", lambda: tmp_path)
    (tmp_path / TAG).mkdir()
    path = tmp_path / TAG / "recipe-lifecycle-conversion-currency-codes.json"

    def write(ok=True, account="rtpe-ec", realm="staging", live=True):
        path.write_text(json.dumps({"live": live, "who": {"service_account": account}, "where": {"realm": realm},
                                    "data": [{"call": "conversion.upsertCurrencyOne", "ok": True},
                                             {"call": "conversion.upsertCurrencyCode", "ok": ok}]}), encoding="utf-8")

    found = {f"{TAG}_K", f"{TAG}_C1"}
    assert leftovers.accepted(TAG, found, account="rtpe-ec", realm="staging") == {}  # no report of the run: nothing accepted
    write()
    accepted = leftovers.accepted(TAG, found, account="rtpe-ec", realm="staging")
    assert list(accepted) == [f"{TAG}_K"] and "currency-code-per-run" in accepted[f"{TAG}_K"]
    assert leftovers.accepted(TAG, found, account="control-developers", realm="staging") == {}
    assert leftovers.accepted(TAG, found, account="rtpe-ec", realm="qa1s1") == {}
    for broken in ({"ok": False}, {"account": "rtpe-ec2"}, {"live": False}):
        write(**broken)
        assert leftovers.accepted(TAG, found, account="rtpe-ec", realm="staging") == {}, broken
    write()
    checks = [leftovers.Check("conversion.currencyCodeList", "u", 200, [f"{TAG}_K"])]
    text = leftovers.summarize(checks, TAG, leftovers.accepted(TAG, {f"{TAG}_K"}, account="rtpe-ec", realm="staging"))
    assert f"ACCEPTED {TAG}_K" in text and "not a failure" in text and "left in place" not in text
    listed = {o["object"]: o for o in leftovers.config()["permanent"]["objects"]}
    assert listed["QA202611281620SMV8_K"]["accepted"] is False  # before the decision: reported, never accepted by rule
    assert listed["QA202611301609Z4ZJ_K"]["accepted"] is True  # the one verification run after the decision
    assert leftovers.accepted("QA202611281620SMV8", {"QA202611281620SMV8_K"}, account="rtpe-ec", realm="staging") == {}
    data = rec.load_recipe("lifecycle-conversion-currency-codes")
    assert rec.blocked_for(data, "rtpe-ec", "staging") is None and rec.blocked_for(data, "control-developers", "staging")


# ----------------------------------------------------------------------------- approved cleanups (one object, once)

WHO = {"service_account": "control-developers", "tenant": "16ec632f-7bb3-4b3d-8af8-d332088b9f2d",
       "environment": "d783b71e-5977-481e-8bd8-e7bb1e2c5384"}


def _approval(**over):
    e = {"id": "test-approval", "approved_by": "user, test", "realm": "staging", "namespace": "PODPPS", "tenant": WHO["tenant"],
         "environment": WHO["environment"], "service_account": "control-developers", "suite": "e2e", "run_tag": TAG,
         "object": f"{TAG}_C", "read": {"call": "conversion.currencyOne", "path": {"id": f"{TAG}_C"}},
         "delete": {"call": "conversion.deleteCurrency", "path": {"id": f"{TAG}_C"}}}
    return {**e, **over}


def _run_reports(folder, *, found=(f"{TAG}_C",), create_status=200, live=True, recipe=True):
    """runs/<TAG>/: the run's recipe report (the ledger: a create step and the cleanup it registered, which failed) and
    its read-only leftover report."""
    (folder / TAG).mkdir(exist_ok=True)
    rows = [{"step": "create_currency", "call": "conversion.upsertCurrencyOne", "status": create_status, "ok": True, "cleanup": False,
             "url": "https://conversion-pps.staging.proscloud.com/api/currency"},
            {"step": "cleanup create_currency", "call": "conversion.deleteCurrency", "status": 500, "ok": False, "cleanup": True,
             "url": f"https://conversion-pps.staging.proscloud.com/api/currency/id/{TAG}_C"}]
    if recipe:
        (folder / TAG / "recipe-e2e-mini.json").write_text(json.dumps(
            {"testid": TAG, "kind": "recipe-e2e-mini", "when_utc": "2026-11-27T12:00:00+00:00", "live": live, "who": WHO,
             "where": {"realm": "staging", "namespace": "PODPPS", "suite": "e2e"}, "data": rows}))
    (folder / TAG / "leftovers.json").write_text(json.dumps({"live": True, "data": [{"call": "conversion.currencyList", "found": list(found)}]}))


@pytest.fixture()
def cleanup_world(tmp_path, monkeypatch):
    """runs/ and catalog/approved-cleanups.yaml under tmp_path (nothing of the repo is read or written)."""
    from rtpe_qa import approved, report

    runs = tmp_path / "runs"
    runs.mkdir()
    record = tmp_path / "approved-cleanups.yaml"
    record.write_text(approved.dump({"approvals": [_approval()]}), encoding="utf-8")
    monkeypatch.setattr(report, "runs_dir", lambda: runs)
    monkeypatch.setattr(approved, "record_path", lambda: record)
    return runs, record


def test_committed_approvals_are_well_formed_and_the_currency_had_its_one_attempt():
    from rtpe_qa import approved

    for e in approved.entries().values():
        approved.validate(e)
    assert approved.attempts("QA202611272317CRRZ_C")  # user 2026-11-27: the standing approval does not reopen it
    assert approved.load_record()["standing"]["decided_by"].startswith("user")


def test_approved_cleanup_needs_the_run_report_ledger(cleanup_world, capsys):
    """User decisions 2026-11-27: only objects a run report of the agent shows as created (2xx) are ever covered, and the
    DELETE is the cleanup that run registered for them."""
    from rtpe_qa import approved
    from rtpe_qa.protected import ProtectedDataError
    from rtpe_qa.target import GuardError

    runs, _ = cleanup_world
    target = resolve_target("qa2", suite="e2e", service_account="control-developers", env={})
    _run_reports(runs, recipe=False)
    with pytest.raises(ProtectedDataError, match="no live run report"):
        approved.check_target(_approval(), target)
    _run_reports(runs, live=False)  # a dry run records nothing
    with pytest.raises(ProtectedDataError, match="no live run report"):
        approved.check_target(_approval(), target)
    _run_reports(runs, create_status=400)  # the create did not succeed
    with pytest.raises(ProtectedDataError, match="no live run report"):
        approved.check_target(_approval(), target)
    _run_reports(runs, found=[f"{TAG}_C2"])
    with pytest.raises(GuardError, match="not in the live leftover report"):
        approved.check_target(_approval(), target)
    _run_reports(runs)
    evidence = approved.check_target(_approval(), target)
    assert evidence["ledger"]["step"] == "create_currency" and evidence["ledger"]["cleanup"]["path"] == {"id": f"{TAG}_C"}
    refused = [
        _approval(object="CURR1", read={"call": "conversion.currencyOne", "path": {"id": "CURR1"}},
                  delete={"call": "conversion.deleteCurrency", "path": {"id": "CURR1"}}),            # dataset
        _approval(object=f"{TAG}_D", read={"call": "dimension.getDimensionMetadata_1", "path": {"dimName": f"{TAG}_D"}},
                  delete={"call": "dimension.deleteDimension_1", "path": {"dimName": f"{TAG}_D"}}),  # not in the ledger
        _approval(delete={"call": "uom.deleteCurrency", "path": {"id": f"{TAG}_C"}}),                # not the registered cleanup
        _approval(delete={"call": "conversion.currencyOne", "path": {"id": f"{TAG}_C"}}),            # not a delete
        _approval(tenant="00000000-0000-0000-0000-000000000000"),                                    # another target
        _approval(approved_by="agent"),                                                              # nobody approved it
    ]
    for e in refused:
        with pytest.raises((GuardError, ProtectedDataError)):
            approved.check_target(e, target)
    with pytest.raises(ProtectedDataError):
        DataGuard.approved_cleanup(TAG, ["CURR1"])
    exact = DataGuard.approved_cleanup(TAG, [f"{TAG}_C"])
    assert exact.owns(f"{TAG}_C") and not exact.owns(f"{TAG}_C2") and not exact.owns(f"{TAG}_D")
    assert cli.main(["approved-cleanup", "nope", "--realm", "qa2"], env={}) == 2
    assert "No approval 'nope'" in capsys.readouterr().err


def test_tool_session_ledgers_are_evidence_and_an_unanswered_create_needs_the_user(cleanup_world):
    """A tool session's ledger.jsonl proves a 2xx create (standing approval) or, with the user's explicit approval only
    (user 2026-11-28, QA202611281739VPD5_CAT0), a create the session sent for exactly that object without an answer."""
    from rtpe_qa import approved
    from rtpe_qa.protected import ProtectedDataError

    runs, _ = cleanup_world
    (runs / TAG).mkdir()
    (runs / TAG / "session.json").write_text(json.dumps(
        {"tag": TAG, "live": True, "realm": "staging", "namespace": "PODPPS", "suite": "e2e", "account": "control-developers",
         "account_id": "6d5d4823-43b5-47d7-b17e-0623d99f38a2", "tenant_id": WHO["tenant"], "environment_id": WHO["environment"]}))
    cat, lt = f"{TAG}_CAT", f"{TAG}_L"
    records = [
        {"type": "call", "tool": "create_uom_category", "invocation": 1, "op": "uom.CreateUomCategory", "method": "POST",
         "status": None, "note": "ReadTimeout"},
        {"type": "tool", "tool": "create_uom_category", "invocation": 1, "status": "fail",
         "params": {"category": cat, "base_uom": f"{TAG}_BASE"}},
        {"type": "create", "tool": "create_lookup_table", "invocation": 2, "kind": "lookup_table", "name": lt, "status": 201,
         "op": "lookup.createTableMetadata", "delete": {"call": "lookup.deleteTableMetadataByName", "path": {"table-name": lt}}},
        {"type": "delete", "tool": "delete_lookup_table", "invocation": 3, "kind": "lookup_table", "name": lt, "status": 500},
    ]
    (runs / TAG / "ledger.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\n")
    table = approved.standing_entry(TAG, lt)  # a 2xx create in the session ledger: the standing approval covers it
    assert table["delete"] == {"call": "lookup.deleteTableMetadataByName", "path": {"table-name": lt}}
    with pytest.raises(ProtectedDataError, match="explicit approval"):
        approved.standing_entry(TAG, cat)  # no answer: never under the standing approval
    ev = approved.ledger(TAG, cat, unanswered_ok=True)
    assert ev["status"] is None and ev["unanswered"] == "ReadTimeout"
    assert ev["delete"] == {"call": "uom.DeleteCategory", "path": {"categoryId": cat}}
    with pytest.raises(ProtectedDataError):
        approved.ledger(TAG, f"{TAG}_OTHER", unanswered_ok=True)  # the session never sent it

def test_standing_approval_takes_its_target_from_the_ledger_and_gives_one_attempt(cleanup_world, capsys):
    """User decision 2026-11-27 (durable): a run-tagged leftover whose create a run report records may be cleaned up
    without asking: GET, one DELETE, GET. A failed DELETE is reported and the object is never tried again."""
    from rtpe_qa import approved
    from rtpe_qa.protected import ProtectedDataError

    runs, _ = cleanup_world
    _run_reports(runs)
    e = approved.standing_entry(TAG, f"{TAG}_C")
    assert e["approved_by"] == approved.STANDING and e["read"] == {"call": "conversion.currencyOne", "path": {"id": f"{TAG}_C"}}
    assert e["delete"] == {"call": "conversion.deleteCurrency", "path": {"id": f"{TAG}_C"}} and e["service_account"] == "control-developers"
    for obj in (f"{TAG}_D", "CURR1", "QA202611271200WXYZ_C"):  # not created per the report / no run tag / another run
        with pytest.raises(ProtectedDataError):
            approved.standing_entry(TAG, obj)
    argv = ["approved-cleanup", "--standing", "--run-tag", TAG, "--object", f"{TAG}_C", "--realm", "qa2"]
    assert cli.main(argv, env={}) == 0 and "standing approval" in capsys.readouterr().out  # dry run
    assert cli.main(["approved-cleanup", "test-approval", "--standing", "--run-tag", TAG, "--object", f"{TAG}_C",
                     "--realm", "qa2"], env={}) == 2
    rows = [{"step": "read before", "method": "GET", "status": 200, "elapsed_ms": 100, "body": "{}"},
            {"step": "delete (once)", "method": "DELETE", "status": 500, "elapsed_ms": 5300, "body": "logged (ID abc)"},
            {"step": "read after", "method": "GET", "status": 200, "elapsed_ms": 90, "body": "{}"}]
    approved.record_execution(e, "QA202611280230ABCD", rows, False, "NOT deleted: the object remains")
    recorded = approved.entries()[e["id"]]["executed"]
    assert recorded["testid"] == "QA202611280230ABCD" and "500 after 5300 ms" in recorded["requests"][1]
    assert approved.attempts(f"{TAG}_C") and approved.entries()["test-approval"].get("executed") is None
    capsys.readouterr()
    assert cli.main(argv, env={}) == 2  # never a second attempt, under any approval
    assert "never tried again" in capsys.readouterr().err
    assert cli.main(["approved-cleanup", "test-approval", "--realm", "qa2"], env={}) == 2


@pytest.mark.parametrize("before, deleted, after, ok, methods", [
    (200, 500, 200, False, ["GET", "DELETE", "GET"]),   # qa2 2026-11-27: the DELETE answered 500, the object stayed
    (200, 204, 404, True, ["GET", "DELETE", "GET"]),
    (404, None, None, True, ["GET"]),                    # already absent: no DELETE
])
def test_approved_cleanup_sends_one_delete_and_never_retries(key_path, cleanup_world, capsys, before, deleted, after, ok, methods):
    from rtpe_qa import approved

    seen = []
    reads = iter([before, after])

    def handler(request):
        seen.append(request.method)
        if request.method == "DELETE":
            return httpx.Response(deleted, json={"code": deleted, "message": "logged (ID abc)"})
        return httpx.Response(next(reads), json={"id": f"{TAG}_C"})

    client = _live_client(handler, key_path, suite="e2e")
    client.guard = DataGuard.approved_cleanup(TAG, [f"{TAG}_C"])
    result, rows, note = approved.run(_approval(), client, approved.plan(_approval(), client))
    assert result is ok and seen == methods and len(rows) == len(methods)
    assert "approved by: user, test" in approved.summarize(_approval(), rows, result, note)
    runs, _ = cleanup_world
    _run_reports(runs)
    assert cli.main(["approved-cleanup", "test-approval", "--realm", "qa2"], env={}) == 0  # dry run: nothing sent
    assert "DRY_RUN" in capsys.readouterr().out


# ----------------------------------------------------------------------------- accounts: EC targets and whoami

def test_explicit_ec_account_means_the_heavy_target_but_never_disruptive_steps_in_other_recipes(capsys):
    """User 2026-11-27: conversion-units runs on rtpe-ec. Disruptive operations stay in heavy recipes only."""
    from rtpe_qa.target import ec_account

    assert ec_account("rtpe-ec") and ec_account("139327cd-16e8-48ff-9354-6d104d02b246") and not ec_account("control-developers")
    assert cli.main(["recipe", "run", "lifecycle-conversion-units", "--realm", "qa2", "--service-account", "rtpe-ec"], env={}) == 0
    out = capsys.readouterr().out
    assert "suite            : heavy" in out and "rtpe-ec" in out
    data = {**recipe.load_recipe("lifecycle-dimension-index"), "suite": "functional"}  # disruptive steps in a non-heavy recipe
    client = _dry_client("heavy", "rtpe-ec")
    run = recipe.RecipeRun(data, client, sweep.Resolver(client.target), live=False)
    run.run()
    refused = [r for r in run.results if "runs only in heavy recipes" in r.detail]
    assert refused and not recipe.passed(run)


def test_whoami_reads_tenant_and_environment_without_printing_the_token(key_path, capsys):
    from rtpe_qa import identity

    seen = {"userId": "urn:pros:portal:acct:6d5d4823-43b5-47d7-b17e-0623d99f38a2", "tenantId": WHO["tenant"],
            "tenantName": "Control Developers", "environmentId": WHO["environment"], "environmentName": "Rafael Gallardo",
            "supportUser": False}
    client = _live_client(lambda request: httpx.Response(200, json=seen), key_path, suite="health")
    found = identity.read(client)
    assert found == {k: seen[k] for k in identity.FIELDS}  # userId and the rest are dropped
    verdict, lines = identity.compare(client.target, found)
    assert verdict == "match" and all("matches the catalog" in line for line in lines)
    verdict, lines = identity.compare(client.target, {**found, "environmentId": "00000000-0000-0000-0000-000000000000"})
    assert verdict == "mismatch" and any("MISMATCH" in line for line in lines)
    from dataclasses import replace

    target = client.target
    uncataloged = replace(target, service_account=replace(target.service_account, environment_id=None))
    assert identity.compare(uncataloged, found)[0] == "not cataloged"
    assert [c.url for c in client.http.calls][-1].endswith("/api/user-details") and TOKEN not in str(found)
    assert cli.main(["whoami", "--realm", "qa2", "--service-account", "rtpe-ec"], env={}) == 0  # dry run
    out = capsys.readouterr().out
    assert "not even a token request" in out and "/user-details" in out



def test_standing_approval_deletes_an_orphaned_hierarchy_through_its_declared_own_route(cleanup_world):
    """qa2 2026-11-28 (QA202611280420OBIZ): the hierarchy's delete through its dimension answered 404 after version
    activations and the hierarchy outlived the dimension. A child's object is the DELETE's last path object."""
    from rtpe_qa import approved
    from rtpe_qa.protected import ProtectedDataError

    runs, record = cleanup_world
    real = yaml.safe_load((approved.catalog.root() / "catalog" / "approved-cleanups.yaml").read_text(encoding="utf-8"))
    record.write_text(approved.dump({"own_routes": real["own_routes"], "approvals": []}), encoding="utf-8")
    (runs / TAG).mkdir()
    base = "https://dimension-pps.staging.proscloud.com/api/dimensions/name"
    rows = [{"step": "create_dimension", "call": "dimension.createDimension", "status": 201, "ok": True, "cleanup": False,
             "url": "https://dimension-pps.staging.proscloud.com/api/dimensions"},
            {"step": "create_hierarchy", "call": "dimension.createHierarchy_1", "status": 201, "ok": True, "cleanup": False,
             "url": f"{base}/{TAG}_D/hierarchies"},
            {"step": "upsertDimensionIndexV2_1", "call": "dimension.upsertDimensionIndexV2_1", "status": 200, "ok": True,
             "cleanup": False, "url": f"{base}/{TAG}_D/index"},
            {"step": "cleanup upsertDimensionIndexV2_1", "call": "dimension.deleteDimensionIndex_1", "status": 204, "ok": True,
             "cleanup": True, "url": f"{base}/{TAG}_D/index"},  # a sub-resource of D: never D's delete (qa2 dry run 2026-11-28)
            {"step": "cleanup create_hierarchy", "call": "dimension.deleteHierarchyByName", "status": 404, "ok": True,
             "cleanup": True, "url": f"{base}/{TAG}_D/hierarchies/name/{TAG}_H"},
            {"step": "cleanup create_dimension", "call": "dimension.deleteDimension_1", "status": 204, "ok": True,
             "cleanup": True, "url": f"{base}/{TAG}_D"}]
    (runs / TAG / "recipe-lifecycle-dimension-index.json").write_text(json.dumps(
        {"kind": "recipe-lifecycle-dimension-index", "when_utc": "2026-11-28T04:20:00+00:00", "live": True, "who": WHO,
         "where": {"realm": "staging", "namespace": "PODPPS", "suite": "e2e"}, "data": rows}))
    (runs / TAG / "leftovers.json").write_text(json.dumps({"live": True, "data": [{"call": "dimension.listDimensions", "found": [f"{TAG}_H"]}]}))
    e = approved.standing_entry(TAG, f"{TAG}_H")
    assert e["delete"] == {"call": "dimension.deleteDimension_1", "path": {"dimName": f"{TAG}_H"}}
    assert e["read"] == {"call": "dimension.getDimensionMetadata_1", "path": {"dimName": f"{TAG}_H"}}
    target = resolve_target("qa2", suite="e2e", service_account="control-developers", env={})
    assert approved.check_target(e, target)["ledger"]["own_route"]
    d = approved.ledger(TAG, f"{TAG}_D")  # the dimension's own cleanup, never the hierarchy's
    assert d["step"] == "create_dimension" and d["delete"] == {"call": "dimension.deleteDimension_1", "path": {"dimName": f"{TAG}_D"}}
    client = _dry_client("e2e")
    client.guard = DataGuard.approved_cleanup(TAG, [f"{TAG}_H"])
    steps = approved.plan(e, client)  # reads at the strongest declared consistency
    assert steps[0][1].headers == {"pros-dimension-consistency": "HIGHEST"} and not steps[1][1].headers
    with pytest.raises(ProtectedDataError):
        approved.check_target({**e, "delete": {"call": "dimension.deleteHierarchyByName",
                                               "path": {"dimName": f"{TAG}_D", "hierarchyName": f"{TAG}_H"}}}, target)
    index = {"call": "dimension.deleteDimensionIndex_1", "path": {"dimName": f"{TAG}_D"}}
    with pytest.raises(ProtectedDataError, match="not the route"):  # a sub-resource delete is never an object's delete
        approved.validate({**e, "object": f"{TAG}_D", "read": {"call": "dimension.getDimensionIndex_1", "path": index["path"]},
                           "delete": index})
