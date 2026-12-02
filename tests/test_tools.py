"""Executable tools: registry, sessions and ledger, guards and tenant policy, the resolver, and live runs against a
stateful fake of the services (httpx.MockTransport). Nothing here reaches a real service."""

import json
import re
from urllib.parse import unquote

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rtpe_qa import report as report_mod
from rtpe_qa.http import Http
from rtpe_qa.tools import deps, registry, runner, session as sessions, tenancy
from rtpe_qa.tools.core import Param, ToolError
from rtpe_qa.target import GuardError

NOSLEEP = {"sleep": lambda s: None}


@pytest.fixture(autouse=True)
def isolated_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "runs_dir", lambda: tmp_path / "runs")
    monkeypatch.setattr(sessions, "locks_dir", lambda: tmp_path / "locks")
    monkeypatch.setattr(report_mod, "runs_dir", lambda: tmp_path / "runs")
    return tmp_path


@pytest.fixture()
def env(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "privatekey.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return {"PRIVATE_KEY_PATH": str(path)}


class FakeRtpe:
    """Just enough state for the slice tools: dimensions, levels, nodes, tables, records, methods, currencies."""

    def __init__(self, currency_delete_status=204):
        self.dims, self.tables, self.records, self.methods, self.currencies, self.pairs = {}, {}, {}, {}, {}, {}
        self.currency_delete_status = currency_delete_status
        self.sent = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.raw_path.decode()).split("?")[0]
        host = request.url.host.split(".")[0].replace("-pps", "")
        method = request.method
        if path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        self.sent.append((method, host, path))
        body = json.loads(request.content) if request.content and request.headers.get("content-type", "").startswith("application/json") else None
        p = path[len("/api"):]
        if host == "dimension":
            if method == "POST" and p == "/dimensions":
                self.dims[body["name"]] = {"id": f"dim-{len(self.dims)}", "aspects": {}, "nodes": {}}
                return httpx.Response(201, json={"id": self.dims[body["name"]]["id"], "name": body["name"]})
            m = re.fullmatch(r"/dimensions/name/([^/]+)(/aspects(/name/([^/]+)/nodes(/batch|/name/([^/]+))?)?)?", p)
            if m:
                d = self.dims.get(m.group(1))
                if d is None:
                    return httpx.Response(404, json={"errorID": "DIM-001101"})
                if method == "POST" and m.group(2) == "/aspects":
                    d["aspects"][body["name"]] = f"asp-{body['name']}"
                    return httpx.Response(201, json={"id": d["aspects"][body["name"]], "name": body["name"]})
                if method == "POST" and m.group(5) == "/batch":
                    for n in body["nodes"]:
                        d["nodes"][n["name"]] = m.group(4)
                    return httpx.Response(200, json={"nodes": [{"name": n["name"]} for n in body["nodes"]]})
                if method == "GET" and m.group(6):
                    return httpx.Response(200, json={"name": m.group(6), "id": "n-" + m.group(6)}) if m.group(6) in d["nodes"] else httpx.Response(404)
                if method == "GET" and not m.group(2):
                    return httpx.Response(200, json={"id": d["id"], "name": m.group(1),
                                                     "aspects": [{"name": a, "id": i} for a, i in d["aspects"].items()]})
                if method == "DELETE" and not m.group(2):
                    del self.dims[m.group(1)]
                    return httpx.Response(204)
        if host == "lookup":
            if method == "POST" and p == "/table":
                self.tables[body["name"]] = f"tbl-{len(self.tables)}"
                return httpx.Response(201, json={"id": self.tables[body["name"]], "name": body["name"]})
            m = re.fullmatch(r"/table/id/([^/]+)/data/scope/batch", p)
            if m and method == "POST":
                name = next(n for n, i in self.tables.items() if i == m.group(1))
                for item in body["batch"]:
                    self.records[(name, item["key"][0]["nodeName"])] = item["records"][0]["values"][0]["value"]
                return httpx.Response(200, json={"batch": [{"key": i["key"]} for i in body["batch"]]})
            m = re.fullmatch(r"/table/name/([^/]+)(/data;col1/nameKey;[^=]+=(.+))?", p)
            if m:
                if method == "DELETE":
                    self.tables.pop(m.group(1), None)
                    return httpx.Response(204)
                if m.group(1) not in self.tables:
                    return httpx.Response(404)
                if m.group(2):
                    value = self.records.get((m.group(1), m.group(3)))
                    return httpx.Response(200, json={"values": [{"name": "col1", "value": value}]}) if value else httpx.Response(204)
                return httpx.Response(200, json={"name": m.group(1), "id": self.tables[m.group(1)]})
        if host == "evaluation":
            if method == "POST" and p == "/method":
                self.methods[body["name"]] = body
                return httpx.Response(201, json={"id": f"pm-{len(self.methods)}", "name": body["name"]})
            m = re.fullmatch(r"/method/name/([^/]+)(/values/batch)?", p)
            if m:
                if method == "DELETE":
                    self.methods.pop(m.group(1), None)
                    return httpx.Response(204)
                pm = self.methods.get(m.group(1))
                if pm is None:
                    return httpx.Response(404)
                if m.group(2):
                    table = re.search(r'SEARCH,"([^"]+)"', pm["elements"][0]["formula"]).group(1)
                    return httpx.Response(200, json={"itemResults": [
                        {"elements": [{"name": "Element1", "value": self.records.get((table, i["key"][0]["nodeName"]))}]}
                        for i in body["batchItems"]]})
                return httpx.Response(200, json={"name": m.group(1), "elements": pm["elements"]})
        if host == "conversion":
            if method == "POST" and p == "/currency":
                self.currencies[body["id"]] = body
                return httpx.Response(201, json={"id": body["id"]})
            m = re.fullmatch(r"/currency/id/([^/]+)", p)
            if m:
                if method == "DELETE":
                    if self.currency_delete_status == 500:  # the shape conversion answered in qa2 (QA202611272317CRRZ)
                        return httpx.Response(500, json={"code": 500, "message": "There was an error processing your request. "
                                                                                 "It has been logged (ID edcc1bc3c4aa630f)."})
                    self.currencies.pop(m.group(1), None)
                    return httpx.Response(204)
                return httpx.Response(200, json={"id": m.group(1)}) if m.group(1) in self.currencies else httpx.Response(404)
            if method == "POST" and p == "/currency/conversion/upsert":
                self.pairs[f"{body['base']}/{body['quote']}"] = body["rates"][0]
                return httpx.Response(200, json={})
            if method == "POST" and p == "/currency/conversion/fetch":
                return httpx.Response(200, json={"conversions": [
                    {"base": c["base"], "quote": c["quote"], "rate": self.pairs.get(f"{c['base']}/{c['quote']}")} for c in body["conversions"]]})
            m = re.fullmatch(r"/currency/conversion/pair/([^/]+)/([^/]+)", p)
            if m and method == "DELETE":
                self.pairs.pop(f"{m.group(1)}/{m.group(2)}", None)
                return httpx.Response(204)
        if host == "uom" and p == "/user-details":
            return httpx.Response(200, json={"tenantId": "16ec632f-7bb3-4b3d-8af8-d332088b9f2d", "tenantName": "x",
                                             "environmentId": "d783b71e-5977-481e-8bd8-e7bb1e2c5384", "environmentName": "y"})
        if method == "GET":  # leftover lists and anything else: nothing carries the tag
            return httpx.Response(404 if "/name/" in p or "/id/" in p else 200, json=[] if "/name/" not in p else {})
        return httpx.Response(418, text=f"fake: unexpected {method} {host} {p}")


def live(fake, s, name, params, env):
    http = Http(dry_run=False, transport=httpx.MockTransport(fake))
    return runner.execute(name, params, session=s, live=True, env=env, http=http, **NOSLEEP)


# ----------------------------------------------------------------------------- registry and parameters

def test_registry_is_valid_and_every_tool_has_a_schema():
    assert registry.validate() == []
    for t in registry.tools().values():
        schema = t.input_schema()
        assert schema["type"] == "object" and set(schema["required"]) <= set(schema["properties"])
        assert t.side_effect == "read" or t.cleanup or not t.produces, t.name


def test_parameters_coerce_cli_strings_and_reject_bad_values():
    assert Param("n", "integer", "").coerce("3") == 3
    assert Param("a", "array", "", items="string").coerce("x,y") == ["x", "y"]
    assert Param("a", "array", "", items="integer").coerce("[1, 2]") == [1, 2]
    assert Param("b", "boolean", "").coerce("false") is False
    with pytest.raises(ToolError):
        Param("n", "integer", "", minimum=1).coerce("0")
    with pytest.raises(ToolError, match="unknown parameter"):
        registry.get("create_dimension").bind({"nope": 1})
    with pytest.raises(ToolError, match="missing parameter"):
        registry.get("add_nodes").bind({})


def test_resolver_orders_prerequisites_and_cleanup():
    plan = deps.plan_prerequisites("evaluate_price_items", dataset_currency="CURR1")
    tools = [s["tool"] for s in plan["steps"]]
    assert tools == ["create_dimension", "add_nodes", "create_lookup_table", "upsert_currency", "load_lookup_records",
                     "create_pricing_method", "evaluate_price_items"]
    assert plan["steps"][3]["skipped"] and plan["steps"][4]["params"]["currency"] == "CURR1"
    assert [c["tool"] for c in plan["cleanup"]] == ["delete_pricing_method", "delete_lookup_table", "delete_dimension"]
    with_currency = deps.plan_prerequisites("fetch_conversions", currency_allowed=True)
    assert [s["tool"] for s in with_currency["steps"]] == ["upsert_currency", "upsert_currency_pair", "fetch_conversions"]
    read = deps.plan_prerequisites("evaluate_price_items", mode="read", dataset="dataset1")
    assert read["steps"][0]["params"]["method"] == "PM3" and not read["cleanup"]
    with pytest.raises(ToolError, match="writes"):
        deps.plan_prerequisites("create_dimension", mode="read", dataset="dataset1")


# ----------------------------------------------------------------------------- policy

def test_tenant_policy_asks_before_using_shared_tenants(approvals):
    with pytest.raises(tenancy.PolicyError, match="approval before every use"):
        sessions.Session.open("qa2", service_account="global-platform-qe", env={})
    with pytest.raises(tenancy.PolicyError, match="approval before every use"):
        sessions.Session.open("qa1", service_account="company-p", env={})
    with pytest.raises(tenancy.PolicyError, match="consumed it"):  # one-time, used by QA2026112815469QSO
        sessions.Session.open("qa1", service_account="company-p", approval="companyp-qa1-whoami", env={})
    with pytest.raises(tenancy.PolicyError, match="currency-delete-500-repro is closed"):  # history: covers nothing
        sessions.Session.open("qa2", service_account="company-p", approval="currency-delete-500-repro", env={})
    approvals("cp-currency", {"company-p": ["staging"]}, tools=["upsert_currency", "read_currency", "delete_currency"])
    s = sessions.Session.open("qa2", service_account="company-p", approval="cp-currency", env={})
    assert runner.execute("upsert_currency", {}, session=s, live=False, env={}).status == "planned"  # a new user approval
    refused = runner.execute("create_dimension", {}, session=s, live=False, env={})
    assert refused.status == "refused" and "not covered by approval" in refused.error
    assert tenancy.account_policy("control-developers").long_limit_s == 300
    assert tenancy.account_policy("rtpe-ec3").ask_before == "never"


def test_a_one_time_approval_is_consumed_by_one_live_session(tmp_path, monkeypatch):
    raw = {"approvals": [{"id": "once-test", "date": "2026-11-28", "by": "user (test)", "once": True,
                          "accounts": {"company-p": ["staging"]}, "tools": ["whoami"]}]}
    monkeypatch.setattr(tenancy, "_approvals_raw", lambda: raw)
    monkeypatch.setattr(tenancy, "consumed_path", lambda: tmp_path / "approvals-consumed.yaml")
    sessions.Session.open("qa2", service_account="company-p", approval="once-test", env={})  # a dry session plans only
    live_one = sessions.Session.open("qa2", service_account="company-p", approval="once-test", live=True, env={})
    assert tenancy.consumed_by(raw["approvals"][0]) == live_one.tag
    with pytest.raises(tenancy.PolicyError, match=f"session {live_one.tag} consumed it"):
        sessions.Session.open("qa2", service_account="company-p", approval="once-test", live=True, env={})
    assert runner.execute("whoami", {}, session=live_one, live=False, env={}).status == "planned"  # still its own


def test_currencies_are_created_only_where_their_deletes_work(approvals):
    """User decision 2026-11-30 (coordinator 2026-12-02): a standing rule lifts upsert_currency for rtpe-ec and rtpe-ec2 in
    qa2 only; never control-developers in any realm, whatever an approval says; company-p and smoke-test need a new
    approval from the user; a closed approval, or a one-time one used up by another session, lifts nothing."""
    from rtpe_qa.cli_tools import plan_for

    def currency(session) -> object:
        return runner.execute("upsert_currency", {}, session=session, live=False, env={})

    for realm in ("qa1", "qa2"):
        cd = sessions.Session.open(realm, env={})
        refused = currency(cd)
        assert refused.status == "refused" and "never runs with control-developers" in refused.error, realm
        skipped = plan_for("fetch_conversions", session_tag=cd.tag)["steps"][0]
        assert skipped["tool"] == "upsert_currency" and skipped["skipped"]  # the dependency plan does not create one
    for account in ("rtpe-ec", "rtpe-ec2"):
        assert currency(sessions.Session.open("qa2", service_account=account, env={})).status == "planned", account
    ec3 = sessions.Session.open("qa2", service_account="rtpe-ec3", env={})
    assert "standing rule lifts it only for rtpe-ec (staging), rtpe-ec2 (staging)" in currency(ec3).error
    with pytest.raises(tenancy.PolicyError, match="currency-delete-500-repro is closed"):
        sessions.Session.open("qa2", service_account="smoke-test", approval="currency-delete-500-repro", env={})
    approvals("cd-currency", {"control-developers": ["qa1s1", "staging"]}, tools=["upsert_currency"])
    assert "never runs with control-developers" in currency(sessions.Session.open("qa1", env={})).error
    approvals("smoke-currency", {"smoke-test": ["staging"]}, tools=["upsert_currency", "read_currency", "delete_currency"])
    smoke = sessions.Session.open("qa2", service_account="smoke-test", approval="smoke-currency", env={})
    assert currency(smoke).status == "planned"  # a new approval of the user lifts it in its own session
    narrowed = runner.execute("upsert_currency_pair", {"base": "x", "quotes": ["y"]}, session=smoke, live=False, env={})
    assert narrowed.status == "refused" and "not covered" in narrowed.error
    approvals("closed-ec3", {"rtpe-ec3": ["staging"]}, tools=["upsert_currency"], closed="2026-12-02")
    assert currency(ec3).status == "refused"  # a closed approval lifts nothing, even for an account it names
    once = approvals("once-ec3", {"rtpe-ec3": ["staging"]}, tools=["upsert_currency"], once=True)
    tenancy.consume(tenancy.approvals()[once], ec3.tag)
    assert currency(ec3).status == "planned"  # the session that used it up keeps it
    other = sessions.Session.open("qa2", service_account="rtpe-ec3", env={})
    assert currency(other).status == "refused"  # used up by another session: it lifts nothing here


def test_one_ec_account_per_concurrent_live_session():
    first = sessions.Session.open("qa2", service_account="rtpe-ec", live=True, env={})
    with pytest.raises(GuardError, match="in use by open session"):
        sessions.Session.open("qa2", service_account="rtpe-ec", live=True, env={})
    assert sessions.Session.open("qa2", service_account="rtpe-ec2", live=True, env={}).meta["suite"] == "heavy"
    runner.close(first, live=True, env={}, http=Http(dry_run=False, transport=httpx.MockTransport(FakeRtpe())), **NOSLEEP)
    sessions.Session.open("qa2", service_account="rtpe-ec", live=True, env={})  # released at close


# ----------------------------------------------------------------------------- guards

def test_dry_session_chains_plans_and_refuses_what_it_does_not_own():
    s = sessions.Session.open("qa2", env={})
    tag = s.tag
    for name, params in [("create_dimension", {}), ("add_nodes", {"dimension": "${tag}_D", "level": "L1", "count": 3}),
                         ("create_lookup_table", {"dimension": "${tag}_D", "level": "L1"}),
                         ("load_lookup_records", {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["N1", "N2", "N3"]}),
                         ("create_pricing_method", {"lookups": ["${tag}_L"]})]:
        result = runner.execute(name, params, session=s, live=False, env={})
        assert result.status == "planned", (name, result.error)
    for name, params, why in [("delete_dimension", {"name": "DIM1"}, "not in the ledger"),
                              ("add_nodes", {"dimension": "DIM1", "level": "LEVEL5", "count": 1}, "not in the ledger"),
                              ("create_dimension", {"name": "PLAIN"}, "was not created by this run"),
                              ("delete_dimension", {"name": f"{tag}_OTHER"}, "not in the ledger")]:
        result = runner.execute(name, params, session=s, live=False, env={})
        assert result.status == "refused" and why in result.error, (name, result.error)
    assert runner.execute("create_dimension", {}, session=s, live=True, env={}).error.startswith(f"Session {tag} is a dry session")
    planned = runner.close(s, live=False, env={})
    assert [c["tool"] for c in planned["planned_cleanups"]] == ["delete_pricing_method", "delete_lookup_table", "delete_dimension"]
    assert sessions.Session.load(tag).closed  # a dry session ends with its planned close
    assert runner.execute("create_dimension", {}, session=sessions.Session.load(tag), live=False, env={}).status == "refused"


def test_session_client_refuses_tagged_anchors_the_ledger_does_not_hold(env):
    s = sessions.Session.open("qa2", live=True, env={})
    fake = FakeRtpe()
    fake.dims[f"{s.tag}_X"] = {"id": "dim-x", "aspects": {"L1": "a"}, "nodes": {}}  # exists, carries the tag, not created here
    result = live(fake, s, "add_nodes", {"dimension": f"{s.tag}_X", "level": "L1", "count": 1}, env)
    assert result.status == "refused" and "not in the ledger" in result.error
    assert not [x for x in fake.sent if x[0] != "GET"]


# ----------------------------------------------------------------------------- live against the fake

def test_live_e2e_chain_measures_cleans_up_in_reverse_and_reports(env, isolated_runs):
    fake = FakeRtpe()
    s = sessions.Session.open("qa2", live=True, purpose="unit", env={})
    steps = [("create_dimension", {"levels": ["L1"]}),
             ("add_nodes", {"dimension": "${tag}_D", "level": "L1", "names": ["1", "2", "3"]}),
             ("create_lookup_table", {"dimension": "${tag}_D", "level": "L1"}),
             ("load_lookup_records", {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["1", "2", "3"], "values": [10, 20, 30]}),
             ("create_pricing_method", {"lookups": ["${tag}_L"]}),
             ("evaluate_price_items", {"method": "${tag}_PM", "dimension": "${tag}_D", "nodes": ["1", "2", "3"], "expected": [10, 20, 30]}),
             ("retrieve_lookup_records", {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["2"], "expected": [20]})]
    for name, params in steps:
        result = live(fake, s, name, params, env)
        assert result.status == "ok", (name, result.error, result.checks)
        assert result.calls and all(c["ms"] is not None for c in result.calls)
    assert result.outputs["values"] == {"2": "20"}
    ev = live(fake, s, "evaluate_price_items", {"method": "${tag}_PM", "dimension": "${tag}_D", "nodes": ["3"], "expected": [99],
                                                "timeout_s": 3}, env)
    assert ev.status == "fail" and any("propagation timeout" in c["detail"] for c in ev.checks)
    fake.sent.clear()
    rep = runner.close(s, live=True, env=env, http=Http(dry_run=False, transport=httpx.MockTransport(fake)), **NOSLEEP)
    deletes = [x for x in fake.sent if x[0] == "DELETE"]
    assert [x[1] for x in deletes] == ["evaluation", "lookup", "dimension"]  # reverse dependency order
    assert rep["leftovers"]["found"] == [] and rep["cleanup"]["failed"] == []
    assert rep["result"] == "fail"  # the deliberate mismatch above
    assert rep["metrics"]["time_to_consistency_ms"]["dimension"]["n"] >= 2
    folder = isolated_runs / "runs" / s.tag
    assert {"report.json", "report.md", "metrics.csv", "ledger.jsonl", "session.json"} <= {p.name for p in folder.iterdir()}
    assert "dimension.createDimension" in (folder / "metrics.csv").read_text(encoding="utf-8")
    assert sessions.Session.load(s.tag).closed
    with pytest.raises(GuardError, match="already closed"):
        runner.close(sessions.Session.load(s.tag), live=True, env=env)


def test_a_currency_delete_is_sent_once_and_a_failure_stays_a_reported_leftover(env):
    fake = FakeRtpe(currency_delete_status=500)
    s = sessions.Session.open("qa2", service_account="rtpe-ec", live=True, env={})
    assert live(fake, s, "upsert_currency", {}, env).status == "ok"
    fake.sent.clear()
    result = live(fake, s, "delete_currency", {"code": "${tag}_C1", "timeout_s": 2}, env)
    assert result.status == "fail" and result.outputs["delete_status"] == 500 and result.outputs["gone"] is False
    assert result.evidence["error_ids"] == ["edcc1bc3c4aa630f"]
    assert [x for x in fake.sent if x[0] == "DELETE"] == [("DELETE", "conversion", f"/api/currency/id/{s.tag}_C1")]
    again = live(fake, s, "delete_currency", {"code": "${tag}_C1"}, env)
    assert again.status == "refused" and "already sent" in again.error
    fake.sent.clear()
    rep = runner.close(s, live=True, env=env, http=Http(dry_run=False, transport=httpx.MockTransport(fake)), **NOSLEEP)
    assert not [x for x in fake.sent if x[0] == "DELETE"]  # never re-sent at close
    assert rep["leftovers"]["objects_not_gone"] == [{"kind": "currency", "name": f"{s.tag}_C1"}]


class SingleRecordDeletes(FakeRtpe):
    """lookup refuses single-record deletes with 400 and this error id (HVS-004047 in Control Developers, 2026-11-28)."""

    def __init__(self, error_id):
        super().__init__()
        self.error_id = error_id

    def __call__(self, request):
        path = unquote(request.url.raw_path.decode()).split("?")[0]
        if request.method == "DELETE" and "/nameKey;" in path:
            self.sent.append(("DELETE", "lookup", path))
            return httpx.Response(400, json={"errorID": self.error_id, "errorMessage": "Single record updates are not enabled"})
        return super().__call__(request)


@pytest.mark.parametrize("error_id, status, verdict", [("HVS-004047", "ok", "known"), ("HVS-000400", "fail", "fail")])
def test_a_documented_refusal_the_tool_accepts_is_recorded_as_known(env, error_id, status, verdict):
    fake = SingleRecordDeletes(error_id)
    s = sessions.Session.open("qa2", live=True, env={})
    for name, params in [("create_dimension", {"levels": ["L1"]}),
                         ("add_nodes", {"dimension": "${tag}_D", "level": "L1", "names": ["1"]}),
                         ("create_lookup_table", {"dimension": "${tag}_D", "level": "L1"}),
                         ("load_lookup_records", {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["1"], "values": [10]})]:
        assert live(fake, s, name, params, env).status == "ok", name
    result = live(fake, s, "delete_lookup_records", {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["1"]}, env)
    assert result.status == status
    verdicts = {(d["op"], d["tool"]): d["verdict"] for d in runner.build_report(s)["data"]}
    assert verdicts[("lookup.deleteRecord_2", "delete_lookup_records")] == verdict


class FlappingDimension(FakeRtpe):
    """After a delete the dimension answers 404, then 200 twice, then 404 (qa2 2026-11-28, QA202611281559GJFQ)."""

    def __init__(self):
        super().__init__()
        self.after_delete: list[int] = []
        self.deleted = ""

    def __call__(self, request):
        path = unquote(request.url.raw_path.decode()).split("?")[0]
        if request.method == "GET" and self.after_delete and path == f"/api/dimensions/name/{self.deleted}":
            return httpx.Response(self.after_delete.pop(0), json={"name": self.deleted})
        response = super().__call__(request)
        if request.method == "DELETE" and path.startswith("/api/dimensions/name/") and path.count("/") == 4:
            self.deleted, self.after_delete = path.rsplit("/", 1)[1], [404, 200, 200, 404]
        return response


def test_close_rechecks_read_only_while_deleted_objects_come_back(env):
    fake = FlappingDimension()
    s = sessions.Session.open("qa2", live=True, env={})
    assert live(fake, s, "create_dimension", {}, env).status == "ok"
    waits = []
    rep = runner.close(s, live=True, env=env, http=Http(dry_run=False, transport=httpx.MockTransport(fake)),
                       sleep=waits.append)
    assert rep["leftovers"]["settle"] == {"seen_after_delete": [f"{s.tag}_D"], "waited_s": 90.0, "converged": True}
    assert rep["leftovers"]["found"] == [] and rep["result"] == "pass" and waits == [30.0, 60.0]
    assert [x for x in fake.sent if x[0] == "DELETE"] == [("DELETE", "dimension", f"/api/dimensions/name/{s.tag}_D")]
    tools = {t["tool"]: t for t in rep["tools"]["list"]}
    assert {"wall_ms", "service_ms", "auth_ms", "wait_ms", "local_ms"} <= set(tools["create_dimension"])


def test_whoami_and_health_run_in_a_session(env):
    s = sessions.Session.open("qa2", live=True, env={})
    who = live(FakeRtpe(), s, "whoami", {}, env)
    assert who.status == "ok" and who.outputs["identity"]["tenantId"] == "16ec632f-7bb3-4b3d-8af8-d332088b9f2d"
    plan = runner.execute("health_check", {}, session=s, live=False, env={})
    assert plan.status == "planned" and len(plan.requests) == 22


# ----------------------------------------------------------------------------- front-ends

def test_local_settings_hold_key_paths_only(tmp_path, monkeypatch):
    from rtpe_qa import localsettings

    monkeypatch.setattr(localsettings, "path", lambda: tmp_path / "rtpe-qa.local.yaml")
    (tmp_path / "rtpe-qa.local.yaml").write_text("PRIVATE_KEY_PATH: C:\\keys\\k.pem\nPRIVATE_KEY_PATH_QA1S1: C:\\keys\\q1.pem\n",
                                               encoding="utf-8")
    env = localsettings.environment({})
    assert env["PRIVATE_KEY_PATH"] == "C:\\keys\\k.pem"
    assert localsettings.environment({"PRIVATE_KEY_PATH": "x"})["PRIVATE_KEY_PATH"] == "x"  # the environment wins
    assert localsettings.for_realm(env, "qa1s1")["PRIVATE_KEY_PATH"] == "C:\\keys\\q1.pem"
    # every live CLI command reads the file too (dry runs never pick up a key: no external rehearsal starts because of it)
    assert localsettings.for_live_run({}, live=False, realm="qa2") == {}
    assert localsettings.for_live_run({}, live=True, realm="qa2")["PRIVATE_KEY_PATH"] == "C:\\keys\\k.pem"
    assert localsettings.for_live_run({}, live=True, realm="qa1")["PRIVATE_KEY_PATH"] == "C:\\keys\\q1.pem"
    assert localsettings.for_live_run({"PRIVATE_KEY_PATH": "x"}, live=True, realm="qa2")["PRIVATE_KEY_PATH"] == "x"
    marker = "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5  # built from parts: the repo hygiene test scans for the literal
    (tmp_path / "rtpe-qa.local.yaml").write_text(f"PRIVATE_KEY_PATH: '{marker}'\n", encoding="utf-8")
    with pytest.raises(ValueError, match="never the key itself"):
        localsettings.load()


def test_session_reports_feed_verified_live():
    from rtpe_qa import verified

    report = {"live": True, "kind": "tools-session", "testid": "QA202611281200ABCD", "when_utc": "2026-11-28T12:00:00+00:00",
              "data": [{"op": "dimension.createDimension", "tool": "create_dimension", "verdict": "pass"},
                       {"op": "conversion.deleteCurrency", "tool": "delete_currency", "verdict": "fail"}]}
    assert verified.extract(report) == {"dimension.createDimension": {"tool:create_dimension": "pass"},
                                        "conversion.deleteCurrency": {"tool:delete_currency": "fail"}}


def test_a_call_the_tool_sent_again_counts_by_its_last_attempt():
    """qa2 2026-11-30 (QA2026113022274WBA): DELETE dimension 409 DIM-001010, sent again, 204: the operation passed.
    A call that was not sent again keeps its answer, and so does a second call of the same tool."""
    def call(inv, op, status, attempt=1, label=None):
        return {"invocation": inv, "op": op, "tool": "delete_dimension", "label": label or op, "attempt": attempt,
                "status": status, "ok": 200 <= status < 300}

    retried = [call(1, "dimension.deleteDimension", 409), call(1, "dimension.deleteDimension", 204, attempt=2)]
    assert runner.call_verdicts(retried) == {("dimension.deleteDimension", "delete_dimension"): "pass"}
    assert runner.call_verdicts([call(1, "dimension.deleteDimension_1", 409)]) == {
        ("dimension.deleteDimension_1", "delete_dimension"): "fail"}
    twice = retried + [call(2, "dimension.deleteDimension", 500)]
    assert runner.call_verdicts(twice) == {("dimension.deleteDimension", "delete_dimension"): "fail"}


def test_a_read_that_meets_the_tools_condition_is_verified_and_evaluation_dates_are_optional(env):
    """A readiness read that met its condition is a pass for its operation (it used to leave no verdict); evaluations
    send `on` only when asked: without it the service evaluates now (qa2 2026-11-30: a date alone means midnight, so a
    method updated today was evaluated with its previous version, evaluation-method-update-effective-now)."""
    fake = FakeRtpe()
    s = sessions.Session.open("qa2", live=True, env={})
    for name, params in [("create_dimension", {"levels": ["L1"]}),
                         ("add_nodes", {"dimension": "${tag}_D", "level": "L1", "names": ["1"]}),
                         ("create_lookup_table", {"dimension": "${tag}_D", "level": "L1"}),
                         ("load_lookup_records", {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["1"], "values": [10]}),
                         ("create_pricing_method", {"lookups": ["${tag}_L"]}),
                         ("evaluate_price_items", {"method": "${tag}_PM", "dimension": "${tag}_D", "nodes": ["1"], "expected": [10]})]:
        assert live(fake, s, name, params, env).status == "ok", name
    verdicts = {(d["op"], d["tool"]): d["verdict"] for d in runner.build_report(s)["data"]}
    assert verdicts[("evaluation.getValues", "evaluate_price_items")] == "pass"
    assert verdicts[("dimension.getDimensionMetadata_1", "create_dimension")] == "pass"
    params = {"method": "PM3", "dimension": "DIM1", "nodes": ["7"]}
    plain = runner.execute("evaluate_price_items", params, session=s, live=False, env={})
    dated = runner.execute("evaluate_price_items", {**params, "on": "2026-12-01T10:00:00"}, session=s, live=False, env={})
    assert "on=" not in plain.requests[0]["request"] and "?on=2026-12-01T10:00:00" in dated.requests[0]["request"]


class FakeUom(FakeRtpe):
    """FakeRtpe plus the tenant's product dimension (conversion /configure) and /pop/uom, as observed in qa2 2026-11-28:
    without a product dimension CreateUomCategory answers 500 and the product search 400; BatchDeleteUom answers 500;
    deleting a category removes its units."""

    def __init__(self, product_dim=None):
        super().__init__()
        self.product_dim, self.categories, self.units, self.product_uoms = product_dim, {}, {}, {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.raw_path.decode()).split("?")[0]
        host, method, p = request.url.host.split(".")[0].replace("-pps", ""), request.method, path[len("/api"):]
        if path == "/api/login/oauth2/token" or not (p.startswith("/pop/uom") or p == "/configure/unit/product-dimension"):
            return super().__call__(request)
        self.sent.append((method, host, path))
        body = json.loads(request.content) if request.content and "json" in request.headers.get("content-type", "") else None
        if host == "conversion":
            if method == "GET":
                return (httpx.Response(200, text=self.product_dim) if self.product_dim
                        else httpx.Response(404, json={"errorID": "CONV-001400"}))
            if method == "PUT":
                self.product_dim = request.content.decode()
                return httpx.Response(204)
            self.product_dim = None
            return httpx.Response(204)
        products = set(self.dims.get(self.product_dim, {}).get("nodes", {})) if self.product_dim else set()
        if p == "/pop/uom/category" and method == "POST":
            if not self.product_dim:
                return httpx.Response(500, json={"errorID": "INTERNAL_SERVER_ERROR", "requestID": "UOM-fake500cat"})
            self.categories[body["categoryId"]] = True
            self.units[body["baseUom"]["uomCode"]] = body["categoryId"]
            return httpx.Response(201, json={"categoryId": body["categoryId"]})
        m = re.fullmatch(r"/pop/uom/category/id/([^/]+)", p)
        if m:
            if method == "DELETE":
                self.categories.pop(m.group(1), None)
                self.units = {u: c for u, c in self.units.items() if c != m.group(1)}
                return httpx.Response(204)
            return httpx.Response(200, json={"categoryId": m.group(1)}) if m.group(1) in self.categories else httpx.Response(404)
        if p == "/pop/uom/unit" and method == "POST":
            self.units[body["uomCode"]] = body["categoryId"]
            return httpx.Response(201, json={"uomCode": body["uomCode"]})
        m = re.fullmatch(r"/pop/uom/unit/id/([^/]+)", p)
        if m:
            return httpx.Response(200, json={"uomCode": m.group(1)}) if m.group(1) in self.units else httpx.Response(404)
        if p == "/pop/uom/unit/delete":
            return httpx.Response(500, json={"errorID": "INTERNAL_SERVER_ERROR", "requestID": "UOM-fake500del"})
        if p == "/pop/uom/product/unit" and method in ("POST", "PATCH"):
            assert body["productId"] in products and body["sourceUomCode"] in self.units and body["targetUomCode"] in self.units
            self.product_uoms[(body["productId"], body["sourceUomCode"], body["targetUomCode"])] = body["conversionFactor"]
            return httpx.Response(200, json=body)
        if p == "/pop/uom/product/unit/resolve":
            return httpx.Response(200, json={"productUoms": [
                {"productId": k[0], "sourceUom": k[1], "targetUom": k[2], "conversionFactor": f}
                for k, f in self.product_uoms.items() if k[0] in body["productNames"]]})
        if p == "/pop/uom/product/unit/delete":
            for item in body:
                self.product_uoms.pop((item["productId"], item["sourceUomCode"], item["targetUomCode"]), None)
            return httpx.Response(204)
        if p == "/pop/uom/product/unit/search":
            if not self.product_dim:
                return httpx.Response(400, json={"errorID": "PRODUCT_DIMENSION_NOT_CONFIGURED"})
            q = request.url.params.get("q", "")
            return httpx.Response(200, json={"data": [{"name": n} for n in sorted(products) if q in n], "meta": {}})
        return httpx.Response(418, text=f"fake: unexpected {method} {p}")


def test_product_uoms_on_an_ec_account_snapshot_configure_and_restore(env):
    """D2: the product dimension is configured only by EC accounts in qa2, after a snapshot, and restored at close; the
    category needs it (500 without); product UoMs only for the session's own products."""
    fake = FakeUom()
    s = sessions.Session.open("qa2", service_account="rtpe-ec", live=True, env=env)
    t = s.tag
    early = live(fake, s, "create_uom_category", {}, env)
    assert early.status == "fail" and "UOM-fake500cat" in early.evidence["request_ids"]
    for name, params in (("create_dimension", {"name": f"{t}_D", "levels": ["L1"]}),
                         ("add_nodes", {"dimension": f"{t}_D", "level": "L1", "names": ["1", "2"]}),
                         ("configure_product_dimension", {"dimension": f"{t}_D", "probe_product": "1"}),
                         ("create_uom_category", {}), ("create_uom_units", {"category": f"{t}_CAT", "count": 2}),
                         ("create_product_uoms", {"products": ["1", "2"], "source_uom": f"{t}_BASE",
                                                  "target_uoms": [f"{t}_U1", f"{t}_U2"]}),
                         ("update_product_uom", {"item": f"1|{t}_BASE|{t}_U1", "factor": 7}),
                         ("resolve_product_uoms", {"products": ["1"], "expected": {f"1|{t}_BASE|{t}_U1": 7, f"1|{t}_BASE|{t}_U2": 3}})):
        r = live(fake, s, name, params, env)
        assert r.status == "ok", (name, r.error, r.checks)
    assert fake.product_dim == f"{t}_D" and any(x.get("type") == "snapshot" for x in s.ledger().records)
    batch = live(fake, s, "delete_uom_units", {"codes": [f"{t}_U2"]}, env)
    assert batch.status == "fail" and "UOM-fake500del" in batch.evidence["request_ids"]
    assert live(fake, s, "create_product_uoms", {"products": ["9"], "source_uom": f"{t}_BASE", "target_uoms": [f"{t}_U1"]},
                env).status == "refused"  # not a node of this session
    rep = runner.close(s, live=True, env=env, http=Http(dry_run=False, transport=httpx.MockTransport(fake)), **NOSLEEP)
    assert rep["leftovers"]["found"] == [] and fake.product_dim is None and not fake.categories and not fake.product_uoms
    order = [t["tool"] for t in rep["tools"]["list"]]
    assert order.index("restore_product_dimension") < order.index("delete_dimension")
    assert rep["cleanup"]["failed"] == []

    other = sessions.Session.open("qa2", live=True, env=env)  # control-developers: never tenant-wide
    assert live(fake, other, "invalidate_cache", {"service": "conversion"}, env).status == "refused"
    ec2 = sessions.Session.open("qa2", service_account="rtpe-ec2", live=True, env=env)
    preset = FakeUom(product_dim="SOMEONE_ELSES")
    live(preset, ec2, "create_dimension", {"name": f"{ec2.tag}_D", "levels": ["L1"]}, env)
    refused = live(preset, ec2, "configure_product_dimension", {"dimension": f"{ec2.tag}_D"}, env)
    assert refused.status == "refused" and "cannot be read back" in refused.error and preset.product_dim == "SOMEONE_ELSES"
    assert not [x for x in preset.sent if x[0] == "PUT"]


def test_every_new_tool_plans_through_the_guards_in_a_dry_ec_session(env):
    """A dry session plans each tool's exact requests through the same guards as a live one (nothing is sent)."""
    s = sessions.Session.open("qa2", service_account="rtpe-ec", live=False, env=env)
    t = s.tag
    chain = [("create_dimension", {"name": f"{t}_D", "levels": ["L1"]}),
             ("add_nodes", {"dimension": f"{t}_D", "level": "L1", "names": ["1", "2", "3"]}),
             ("rename_nodes", {"dimension": f"{t}_D", "level": "L1", "renames": {"3": "3R"}}),
             ("set_attributes", {"dimension": f"{t}_D", "level": "L1", "values": {"1": 1, "2": 2}}),
             ("index_dimension", {"dimension": f"{t}_D", "level": "L1", "nodes": ["1"]}),
             ("create_lookup_table", {"name": f"{t}_L", "dimension": f"{t}_D", "level": "L1"}),
             ("load_lookup_records", {"table": f"{t}_L", "dimension": f"{t}_D", "nodes": ["1", "2"], "currency": "CURR1"}),
             ("update_lookup_records", {"table": f"{t}_L", "dimension": f"{t}_D", "nodes": ["1"], "values": [11], "currency": "CURR1"}),
             ("delete_lookup_records", {"table": f"{t}_L", "dimension": f"{t}_D", "nodes": ["2"]}),
             ("create_link", {"name": f"{t}_K", "table": f"{t}_L"}),
             ("create_pricing_method", {"name": f"{t}_PM", "lookups": [f"{t}_L"]}),
             ("update_pricing_method", {"name": f"{t}_PM", "formula": "100"}),
             ("formula_catalog", {}),
             ("bff_dimension", {"dimension": f"{t}_D", "node": "1"}),
             ("bff_evaluate_debug", {"method": f"{t}_PM", "dimension": f"{t}_D", "nodes": ["1"]}),
             ("save_user_data", {"service": "uom", "name": f"{t}_UD"}),
             ("delete_user_data", {"service": "uom", "name": f"{t}_UD"}),
             ("delete_link", {"name": f"{t}_K"}),
             ("delete_nodes", {"dimension": f"{t}_D", "level": "L1", "names": ["2"]}),
             ("delete_dimension_index", {"dimension": f"{t}_D"})]
    for name, params in chain:
        r = runner.execute(name, params, session=s, live=False, env=env)
        assert r.status == "planned", (name, r.error)
    refused = runner.execute("delete_nodes", {"dimension": f"{t}_D", "level": "L1", "names": ["NOT_MINE"]}, session=s, live=False, env=env)
    assert refused.status == "refused" and "not nodes this session added" in refused.error
    cd = sessions.Session.open("qa2", live=False, env=env)
    runner.execute("create_dimension", {"name": f"{cd.tag}_D"}, session=cd, live=False, env=env)
    assert runner.execute("index_dimension", {"dimension": f"{cd.tag}_D"}, session=cd, live=False, env=env).status == "refused"


def test_a_qa1_session_writes_only_little_data(env):
    """User decision 2026-11-28: smoke tests in qa1 create and delete little data (smoke_max_items per tool call)."""
    s = sessions.Session.open("qa1", live=False, env=env)
    assert runner.execute("create_dimension", {"name": f"{s.tag}_D"}, session=s, live=False, env=env).status == "planned"
    big = runner.execute("add_nodes", {"dimension": f"{s.tag}_D", "level": "L1", "count": 500}, session=s, live=False, env=env)
    assert big.status == "refused" and "above 100 items" in big.error
    small = runner.execute("add_nodes", {"dimension": f"{s.tag}_D", "level": "L1", "names": ["1", "2", "3"]}, session=s,
                           live=False, env=env)
    assert small.status == "planned"


# ----------------------------------------------------------------------------- 2026-11-30: metadata, configuration, units

class FakeMeta(FakeRtpe):
    """FakeRtpe plus dimension and table renames, dimension labels (their DELETE answers 500 with a logged id, as
    qa2 2026-11-28: dimension-delete-label-500) and the version list."""

    def __init__(self):
        super().__init__()
        self.labels: dict[str, dict[str, str]] = {}

    def __call__(self, request):
        path = unquote(request.url.raw_path.decode()).split("?")[0]
        method = request.method
        text = request.content.decode() if request.content else ""
        m = re.fullmatch(r"/api/dimensions/name/([^/]+)/(name|labels(/([^/]+))?|versions)", path)
        if m and m.group(1) in self.dims:
            dim = m.group(1)
            self.sent.append((method, "dimension", path))
            if m.group(2) == "name" and method == "PUT":
                if text in self.dims:
                    return httpx.Response(409, json={"errorID": "DIM-001012"})
                self.dims[text] = self.dims.pop(dim)
                self.labels[text] = self.labels.pop(dim, {})
                return httpx.Response(204)
            if m.group(2) == "labels" and method == "POST":
                self.labels.setdefault(dim, {}).update({i["locale"]: i["value"] for i in json.loads(text)})
                return httpx.Response(204)
            if m.group(4) and method == "DELETE":
                return httpx.Response(500, json={"code": 500, "message": "There was an error processing your request. It has "
                                                                         "been logged (ID 0907bcee90fb66d3)."})
        m = re.fullmatch(r"/api/dimensions/id/([^/]+)(/labels(/[^/]+)?)?", path)
        dim = next((n for n, d in self.dims.items() if m and d["id"] == m.group(1)), None)
        if dim is not None:  # the by-id routes: the label DELETE answers 500 (qa2 2026-11-30, QA202611301607L7VG)
            self.sent.append((method, "dimension", path))
            if m.group(3) and method == "DELETE":
                return httpx.Response(500, json={"code": 500, "message": "There was an error processing your request. It has "
                                                                         "been logged (ID 3a80160b9eaefb40)."})
            if m.group(2) and method == "POST":
                self.labels.setdefault(dim, {}).update({i["locale"]: i["value"] for i in json.loads(text)})
                return httpx.Response(204)
            if not m.group(2) and method == "GET":
                path = f"/api/dimensions/name/{dim}"
        if method == "GET" and path.startswith("/api/dimensions/name/") and path.count("/") == 4 and path.rsplit("/", 1)[1] in self.dims:
            dim = path.rsplit("/", 1)[1]
            self.sent.append((method, "dimension", path))
            d = self.dims[dim]
            return httpx.Response(200, json={"id": d["id"], "name": dim, "aspects": [{"name": a, "id": i} for a, i in d["aspects"].items()],
                                             "labels": [{"locale": k, "value": v} for k, v in self.labels.get(dim, {}).items()]})
        m = re.fullmatch(r"/api/table/id/([^/]+)/name", path)
        if m and method == "PUT":
            self.sent.append((method, "lookup", path))
            old = next(n for n, i in self.tables.items() if i == m.group(1))
            self.tables[text] = self.tables.pop(old)
            return httpx.Response(204)
        return super().__call__(request)


def test_renames_keep_the_run_tag_and_the_ledger_follows_them(env, isolated_runs):
    """rename_dimension and rename_lookup_table: the new name must carry the run tag; afterwards the ledger, the
    ownership checks, the cleanup at close, the leftover names and the standing-cleanup evidence use the new name."""
    from rtpe_qa import approved, leftovers

    fake = FakeMeta()
    s = sessions.Session.open("qa2", live=True, env={})
    for name, params in [("create_dimension", {"levels": ["L1"]}),
                         ("add_nodes", {"dimension": "${tag}_D", "level": "L1", "names": ["1"]}),
                         ("create_lookup_table", {"dimension": "${tag}_D", "level": "L1"})]:
        assert live(fake, s, name, params, env).status == "ok", name
    refused = live(fake, s, "rename_dimension", {"dimension": "${tag}_D", "new_name": "NOT_TAGGED"}, env)
    assert refused.status == "refused" and "run tag" in refused.error
    assert live(fake, s, "rename_dimension", {"dimension": "${tag}_D", "new_name": "${tag}_DR"}, env).status == "ok"
    assert live(fake, s, "rename_lookup_table", {"table": "${tag}_L", "new_name": "${tag}_LR"}, env).status == "ok"
    ledger = s.ledger()
    assert ledger.find("dimension", f"{s.tag}_DR") and ledger.find("dimension", f"{s.tag}_D") is None
    assert {r["name"]: r["cleanup"]["params"] for r in ledger.pending()} == {
        f"{s.tag}_LR": {"name": f"{s.tag}_LR"}, f"{s.tag}_DR": {"name": f"{s.tag}_DR"}}
    old = live(fake, s, "add_nodes", {"dimension": "${tag}_D", "level": "L1", "names": ["2"]}, env)
    assert old.status == "refused"  # the old name is no longer this session's object
    assert live(fake, s, "add_nodes", {"dimension": "${tag}_DR", "level": "L1", "names": ["2"]}, env).status == "ok"
    names = leftovers.ledger_names(s.tag)
    assert {f"{s.tag}_D", f"{s.tag}_DR"} <= names["dimension.getDimensionMetadata_1"]
    assert {f"{s.tag}_L", f"{s.tag}_LR"} <= names["lookup.getTableMetadataByName"]
    evidence = approved._session_evidence(s.tag, f"{s.tag}_DR", False)
    assert evidence["delete"] == {"call": "dimension.deleteDimension_1", "path": {"dimName": f"{s.tag}_DR"}}
    assert approved._session_evidence(s.tag, f"{s.tag}_D", False) is None
    fake.sent.clear()
    rep = runner.close(s, live=True, env=env, http=Http(dry_run=False, transport=httpx.MockTransport(fake)), **NOSLEEP)
    assert [(m, p) for m, _, p in fake.sent if m == "DELETE"] == [
        ("DELETE", f"/api/table/name/{s.tag}_LR"), ("DELETE", f"/api/dimensions/name/{s.tag}_DR")]
    assert rep["cleanup"]["failed"] == [] and rep["leftovers"]["found"] == []


def test_labels_are_set_and_a_delete_500_is_the_reported_known_finding(env):
    fake = FakeMeta()
    s = sessions.Session.open("qa2", live=True, env={})
    assert live(fake, s, "create_dimension", {}, env).status == "ok"
    labels = live(fake, s, "set_labels", {"dimension": "${tag}_D", "labels": {"en": "x", "es": "y"}}, env)
    assert labels.status == "ok" and fake.labels[f"{s.tag}_D"] == {"en": "x", "es": "y"}
    result = live(fake, s, "delete_label", {"dimension": "${tag}_D", "locale": "es"}, env)
    assert result.status == "ok" and result.outputs["finding"] == "dimension-delete-label-500"
    assert result.outputs["label_stayed"] is True and result.outputs["error_id"] == "0907bcee90fb66d3"
    assert any("KNOWN dimension-delete-label-500" in c["detail"] for c in result.checks)
    verdicts = {(d["op"], d["tool"]): d["verdict"] for d in runner.build_report(s)["data"]}
    assert verdicts[("dimension.deleteNodeLabel_17", "delete_label")] == "known"  # reported, not hidden as a pass
    again = live(fake, s, "delete_label", {"dimension": "${tag}_D", "locale": "es"}, env)
    assert again.status == "refused" and "already sent" in again.error  # every delete is sent once
    never = live(fake, s, "delete_label", {"dimension": "${tag}_D", "locale": "fr"}, env)
    assert never.status == "refused" and "not in the ledger" in never.error  # only labels this session set


def test_dimension_labels_by_id_use_the_id_from_the_ledger_and_the_same_label(env):
    """by=id sends the dimension's own label routes with the id its create returned; the label is the same object
    through either route, so its one DELETE is not sent again by name; other targets have no by-id variant here."""
    fake = FakeMeta()
    s = sessions.Session.open("qa2", live=True, env={})
    assert live(fake, s, "create_dimension", {}, env).status == "ok"
    dim_id = s.ledger().find("dimension", f"{s.tag}_D")["id"]
    fake.sent.clear()
    assert live(fake, s, "set_labels", {"dimension": "${tag}_D", "labels": {"es": "y"}, "by": "id"}, env).status == "ok"
    assert fake.labels[f"{s.tag}_D"] == {"es": "y"}
    result = live(fake, s, "delete_label", {"dimension": "${tag}_D", "locale": "es", "by": "id"}, env)
    assert result.outputs["finding"] == "dimension-delete-label-500" and result.outputs["error_id"] == "3a80160b9eaefb40"
    assert result.outputs["label_stayed"] is True
    assert [(m, p) for m, _, p in fake.sent if m != "GET"] == [
        ("POST", f"/api/dimensions/id/{dim_id}/labels"), ("DELETE", f"/api/dimensions/id/{dim_id}/labels/es")]
    again = live(fake, s, "delete_label", {"dimension": "${tag}_D", "locale": "es"}, env)
    assert again.status == "refused" and "already sent" in again.error


def test_dimension_tools_reach_every_route_variant_by_name_or_id(env):
    """by / address pick the operation of exactly that path (every object by name or by id; a node without its level
    takes the dimension-level route); ids come from the ledger or are read once by name; nothing else changes."""
    from rtpe_qa.tools import dim_routes

    s = sessions.Session.open("qa2", live=False, env=env)
    t = s.tag

    def run(name, params):
        result = runner.execute(name, params, session=s, live=False, env=env)
        assert result.status == "planned", (name, result.error)
        return re.findall(r"\[(dimension\.\w+), \w+\]", " ".join(str(r.get("request")) for r in result.requests))

    def op(method, path):
        return dim_routes._routes()[(method, path)]

    assert op("POST", "/dimensions/id/{dimID}/aspects") in run("create_dimension", {"name": f"{t}_D", "levels": ["L1", "L2"],
                                                                                     "locales": ["es"], "by": "id"})
    sent = run("add_nodes", {"dimension": f"{t}_D", "level": "L2", "names": ["1", "2", "3"], "single": True,
                             "address": {"level": "id"}})
    assert sent.count(op("POST", "/dimensions/name/{dimName}/aspects/id/{aspectID}/nodes")) == 3
    sent = run("delete_nodes", {"dimension": f"{t}_D", "level": "L2", "names": ["3"],
                                "address": {"dimension": "id", "node": "id"}})
    assert sent.index("dimension.getNodeMetadata_9") < sent.index(  # the node's id is read by name first
        op("DELETE", "/dimensions/id/{dimID}/aspects/name/{aspectName}/nodes/id/{nodeID}"))
    assert op("PUT", "/dimensions/name/{dimName}/nodes/id/{nodeID}/name") in run(  # no level: the dimension-level route
        "rename_nodes", {"dimension": f"{t}_D", "renames": {"2": "2R"}, "address": {"node": "id"}})
    sent = run("set_attributes", {"dimension": f"{t}_D", "attribute": "A1", "values": {"1": 5}, "by": "id"})
    assert op("POST", "/dimensions/id/{dimID}/node-attributes") in sent
    assert op("PUT", "/dimensions/id/{dimID}/nodes/id/{nodeID}/attributes/id/{attributeId}") in sent
    assert op("DELETE", "/dimensions/name/{dimName}/aspects/id/{aspectID}/nodes/name/{nodeName}/attributes/id/{attributeId}") in run(
        "delete_attribute_values", {"dimension": f"{t}_D", "level": "L2", "attribute": "A1", "nodes": ["1"],
                                    "address": {"level": "id", "attribute": "id"}})
    assert op("PUT", "/dimensions/id/{dimID}/node-attributes/name/{attributeName}/name") in run(
        "rename_attribute", {"dimension": f"{t}_D", "attribute": "A1", "new_name": "A1R", "address": {"dimension": "id"}})
    assert op("DELETE", "/dimensions/name/{dimName}/node-attributes/id/{attributeId}") in run(
        "delete_attribute", {"dimension": f"{t}_D", "attribute": "A1R", "address": {"attribute": "id"}})
    assert op("POST", "/dimensions/id/{dimID}/aspects/id/{aspectID}/labels") in run(
        "set_labels", {"target": "level", "dimension": f"{t}_D", "level": "L1", "labels": {"es": "n"}, "by": "id"})
    run("set_labels", {"target": "node", "dimension": f"{t}_D", "node": "1", "labels": {"es": "x"}})
    assert op("DELETE", "/dimensions/name/{dimName}/nodes/id/{nodeID}/labels/{language}") in run(
        "delete_label", {"target": "node", "dimension": f"{t}_D", "node": "1", "locale": "es", "address": {"node": "id"}})
    assert op("PUT", "/dimensions/id/{dimID}/aspects/name/{aspectName}/name") in run(
        "rename_level", {"dimension": f"{t}_D", "level": "L1", "new_name": "L1R", "address": {"dimension": "id"}})
    assert op("DELETE", "/dimensions/name/{dimName}/aspects/id/{aspectID}") in run(
        "delete_level", {"dimension": f"{t}_D", "level": "L1R", "address": {"level": "id"}})
    reads = run("read_dimension", {"name": "DIM1", "level": "LEVEL5", "node": "7", "list": ["levels", "attributes", "values"],
                                   "nodes": ["7", "8"], "by": "id"})
    assert op("GET", "/dimensions/id/{dimID}/aspects/id/{aspectID}/nodes/id/{nodeID}/attributes") in reads
    assert op("POST", "/dimensions/id/{dimID}/aspects/id/{aspectID}/nodes/id") in reads
    bad = runner.execute("delete_nodes", {"dimension": f"{t}_D", "level": "L2", "names": ["1"], "address": {"node": "code"}},
                         session=s, live=False, env=env)
    assert bad.status == "refused" and "address" in bad.error
    level_twice = runner.execute("delete_level", {"dimension": f"{t}_D", "level": "L1R"}, session=s, live=False, env=env)
    assert level_twice.status == "refused" and "already sent" in level_twice.error  # every delete is sent once
    assert run("delete_dimension", {"name": f"{t}_D", "by": "id"})[0] == op("DELETE", "/dimensions/id/{dimID}")


class FakeStaleLabels(FakeMeta):
    """The by-name label DELETE answers 204, the first read shows the label gone and every second read after it comes
    from a stale copy that still holds it (qa2 2026-11-30: dimension-label-delete-stale-reads)."""

    ghost: dict[str, str] = {}
    reads = 0

    def __call__(self, request):
        path = unquote(request.url.raw_path.decode()).split("?")[0]
        m = re.fullmatch(r"/api/dimensions/name/([^/]+)/labels/([^/]+)", path)
        if m and request.method == "DELETE":
            self.sent.append(("DELETE", "dimension", path))
            self.ghost = {m.group(2): self.labels[m.group(1)].pop(m.group(2))}
            self.reads = 0
            return httpx.Response(204)
        if request.method == "GET" and self.ghost and path.startswith("/api/dimensions/name/") and path.count("/") == 4:
            self.reads += 1
            if self.reads % 2 == 0:
                dim = path.rsplit("/", 1)[1]
                saved = dict(self.labels[dim])
                self.labels[dim].update(self.ghost)
                try:
                    return super().__call__(request)
                finally:
                    self.labels[dim] = saved
        return super().__call__(request)


def test_a_deleted_label_read_again_is_the_reported_known_finding(env):
    fake = FakeStaleLabels()
    s = sessions.Session.open("qa2", live=True, env={})
    assert live(fake, s, "create_dimension", {}, env).status == "ok"
    assert live(fake, s, "set_labels", {"dimension": "${tag}_D", "labels": {"es": "y"}}, env).status == "ok"
    result = live(fake, s, "delete_label", {"dimension": "${tag}_D", "locale": "es"}, env)
    assert result.status == "ok" and result.outputs["delete_status"] == 204 and result.outputs["stale_reads"] == 2
    assert any("KNOWN dimension-label-delete-stale-reads" in c["detail"] for c in result.checks)
    assert not any("label es gone" in c["detail"] for c in result.checks if c["check"] == "delete_label:es")


def test_the_default_hierarchy_read_accepts_only_the_documented_none_answer(env):
    """GET .../hierarchies is the dimension's default hierarchy: 404 DIM-010006 means none is configured (output None);
    any other 404 still fails the read."""
    def fake_with(error_id):
        base = FakeRtpe()
        base.dims["DIM1"] = {"id": "dim-1", "aspects": {}, "nodes": {}}

        def fake(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/hierarchies"):
                return httpx.Response(404, json={"errorID": error_id, "errorMessage": "Hierarchy for 'DIM1' not found"})
            if request.method == "GET" and request.url.path == "/api/dimensions/id/dim-1":
                return httpx.Response(200, json={"id": "dim-1", "name": "DIM1", "aspects": []})
            return base(request)
        return fake

    s = sessions.Session.open("qa2", live=True, env={})
    for by in ("name", "id"):
        result = live(fake_with("DIM-010006"), s, "read_dimension", {"name": "DIM1", "list": ["hierarchies"], "by": by}, env)
        assert result.status == "ok" and result.outputs["default_hierarchy_id"] is None
        assert any("default_hierarchy: none configured" in n for n in result.notes)
    other = live(fake_with("DIM-001101"), s, "read_dimension", {"name": "DIM1", "list": ["hierarchies"]}, env)
    assert other.status == "fail" and "not DIM-010006" in other.error


class FakeValues(FakeRtpe):
    """FakeRtpe plus attribute definitions and node attribute values on the by-name routes; a node without a value
    reads 204 No Content, as the spec documents and qa2 answered (2026-11-30, QA2026113022274WBA)."""

    def __init__(self):
        super().__init__()
        self.attributes, self.values = set(), {}

    def __call__(self, request):
        path = unquote(request.url.raw_path.decode()).split("?")[0]
        method = request.method
        m = re.fullmatch(r"/api/dimensions/name/([^/]+)/node-attributes(/name/([^/]+))?", path)
        if m and m.group(1) in self.dims:
            self.sent.append((method, "dimension", path))
            if method == "POST" and not m.group(2):
                name = json.loads(request.content)["name"]
                self.attributes.add((m.group(1), name))
                return httpx.Response(201, json={"id": f"attr-{name}", "name": name})
            if method == "GET" and (m.group(1), m.group(3)) in self.attributes:
                return httpx.Response(200, json={"id": f"attr-{m.group(3)}", "name": m.group(3)})
            return httpx.Response(404, json={"errorID": "DIM-001101"})
        m = re.fullmatch(r"/api/dimensions/name/([^/]+)/aspects/name/([^/]+)/nodes/name/([^/]+)/attributes/name/([^/]+)", path)
        if m and m.group(1) in self.dims:
            self.sent.append((method, "dimension", path))
            key = m.groups()
            if method == "PUT":
                self.values[key] = json.loads(request.content)
                return httpx.Response(204)
            if method == "DELETE":
                return httpx.Response(204) if self.values.pop(key, None) else httpx.Response(404)
            return httpx.Response(200, json=self.values[key]) if key in self.values else httpx.Response(204)
        return super().__call__(request)


def test_a_deleted_attribute_value_reads_204_no_content_and_counts_as_gone(env):
    fake = FakeValues()
    s = sessions.Session.open("qa2", live=True, env={})
    assert live(fake, s, "create_dimension", {"levels": ["L1"]}, env).status == "ok"
    assert live(fake, s, "add_nodes", {"dimension": "${tag}_D", "level": "L1", "names": ["N1"]}, env).status == "ok"
    assert live(fake, s, "set_attributes", {"dimension": "${tag}_D", "level": "L1", "attribute": "A1", "values": {"N1": 3}},
                env).status == "ok"
    result = live(fake, s, "delete_attribute_values", {"dimension": "${tag}_D", "level": "L1", "attribute": "A1", "nodes": ["N1"]}, env)
    assert result.status == "ok"
    assert result.deleted == [{"kind": "attribute_value", "name": "N1#A1", "status": 204, "gone": True}]


def test_new_tools_plan_through_the_guards_and_keep_their_accounts(env):
    """Every new tool plans in a dry EC session; EC-only tools are refused for the default account; a version is not
    activated while the session holds a hierarchy (it would outlive the dimension); a credential value is always a
    placeholder; unit writes are refused live for the accounts of the conversion-units account gap before anything is
    sent (company-p needs the user's approval)."""
    s = sessions.Session.open("qa2", service_account="rtpe-ec", live=False, env=env)
    t = s.tag
    chain = [("create_dimension", {"name": f"{t}_D", "levels": ["L1", "L2"]}),
             ("add_nodes", {"dimension": f"{t}_D", "level": "L1", "names": ["P1", "P2"]}),
             ("add_nodes", {"dimension": f"{t}_D", "level": "L2", "names": ["N1"], "parent_level": "L1", "parents": ["P1"]}),
             ("set_labels", {"target": "node", "dimension": f"{t}_D", "level": "L2", "node": "N1", "labels": {"es": "n"}}),
             ("delete_label", {"target": "node", "dimension": f"{t}_D", "level": "L2", "node": "N1", "locale": "es"}),
             ("move_node", {"dimension": f"{t}_D", "level": "L2", "node": "N1", "parent_level": "L1", "parent": "P2"}),
             ("map_level_dataset", {"dimension": f"{t}_D", "level": "L2"}),
             ("unmap_level_dataset", {"dimension": f"{t}_D", "level": "L2"}),
             ("create_hierarchy", {"dimension": f"{t}_D", "name": f"{t}_H", "levels": ["L2"]}),
             ("create_dimension_version", {"dimension": f"{t}_D"})]
    for name, params in chain:
        assert runner.execute(name, params, session=s, live=False, env=env).status == "planned", name
    version = next(c["name"] for c in s.ledger().creates() if c["kind"] == "dimension_version")
    early = runner.execute("activate_dimension_version", {"dimension": f"{t}_D", "version": version}, session=s, live=False, env=env)
    assert early.status == "refused" and "outlive the dimension" in early.error
    later = [("delete_hierarchy", {"dimension": f"{t}_D", "name": f"{t}_H"}),
             ("activate_dimension_version", {"dimension": f"{t}_D", "version": version}),
             ("delete_dimension_version", {"dimension": f"{t}_D", "version": version}),
             ("create_pricing_method", {"name": f"{t}_PM", "elements": [{"kind": "formula", "formula": "1"}]}),
             ("create_credential", {}), ("update_credential", {"name": f"{t}_CR"}),
             ("create_preprocessor", {"method": f"{t}_PM"}), ("update_preprocessor", {"method": f"{t}_PM", "request": "{} // x"}),
             ("delete_preprocessor", {"method": f"{t}_PM"}), ("delete_credential", {"name": f"{t}_CR"}),
             ("upsert_unit_category", {}), ("upsert_units", {"category": f"{t}_UC"}),
             ("upsert_unit_conversion", {"origin": f"{t}_UA", "target": f"{t}_UB"}),
             ("fetch_unit_conversions", {"pairs": [f"{t}_UA/{t}_UB"]}), ("read_units", {"category": f"{t}_UC", "lists": True}),
             ("delete_unit_conversion", {"origin": f"{t}_UA", "target": f"{t}_UB"}), ("delete_unit", {"unit": f"{t}_UB"}),
             ("delete_unit_category", {"category": f"{t}_UC"})]
    for name, params in later:
        assert runner.execute(name, params, session=s, live=False, env=env).status == "planned", name
    secret = runner.execute("create_credential", {"name": f"{t}_CR2", "value": "s3cr3t"}, session=s, live=False, env=env)
    assert secret.status == "refused" and "placeholder" in secret.error
    cd = sessions.Session.open("qa2", live=False, env=env)
    runner.execute("create_dimension", {"name": f"{cd.tag}_D"}, session=cd, live=False, env=env)
    for name, params in (("create_dimension_version", {"dimension": f"{cd.tag}_D"}), ("create_credential", {})):
        assert runner.execute(name, params, session=cd, live=False, env=env).status == "refused", name
    assert runner.execute("upsert_unit_category", {}, session=cd, live=False, env=env).status == "planned"  # dry: any account
    fake = FakeRtpe()
    gap = sessions.Session.open("qa2", live=True, env=env)
    refused = live(fake, gap, "upsert_unit_category", {}, env)
    assert refused.status == "refused" and "account gap" in refused.error and not fake.sent

# ----------------------------------------------------------------------------- 2026-12-01: every eligible endpoint has a tool

# the 70 eligible endpoints that only recipes reached before 2026-12-01
GAP_2026_12_01 = {
    "conversion": "currencyCodeOne deprecatedUpsertConversion upsertCurrencyCode",
    "dimension": "batchResolve createDimensionNode_2 createDimensionNode_5 createDimensionNodesBatch_2 createDimensionNodesBatch_5 "
                 "getIndex updateHierarchyLevels updateHierarchyLevels_1",
    "evaluation": "debugMethod deleteById getAll getAll_1 getById getGuidanceSupportInfo getOperatorByName getScaleMetadata "
                  "getValue getVersionById getVersionByName getVersionsById get_1 get_2 get_4 renameById request requestBatch "
                  "updateById",
    "lookup": "createRecord createRecordBatch createRecordBatch_1 createRecord_1 deleteLinkByID deleteRecord_1 "
              "deleteTableMetadataByID getCacheConfigurationForLookup getCacheConfigurationForLookupById getLinkByID "
              "getReadConsistencyConfigurationById getReadConsistencyConfigurationByName getTableMetadataByID "
              "retrieveExactRecord_1 retrieveExactRecord_2 retrieveRecord_1 updateLinkByID updateLinkByName updateTableMetadata "
              "updateTableMetadataAccessSequence updateTableMetadataAccessSequenceByName updateTableMetadataByName "
              "upsertMultipleScopeBatchRecords_1 upsertSingleScopeBatchRecords upsertSingleScopeBatchRecords_1",
    "prontoui": "getLookupById getRecordByNameKey getRecordByNameKeyWithId getUser methodEvaluateByIdDebug retrieveDimensionById "
                "retrieveDimensionByIdAndNodeById retrieveDimensionByIdAndNodeByName retrieveDimensionByNameAndNodeById",
    "uom": "UpdateUom UpdateUomCategory getMenus getResources getUser getVersion",
}


def test_every_eligible_operation_is_reached_by_a_tool():
    """Every operation of specs/ that no rule excludes (rtpe_qa.policy) is sent by at least one tool."""
    from rtpe_qa import openapi, policy

    tool_ops = {op for t in registry.tools().values() for op in t.operations}
    excluded = policy.excluded()
    assert [o.key for o in openapi.load_operations() if o.key not in excluded and o.key not in tool_ops] == []


def _planned_ops(s, steps, env) -> set[str]:
    ops = set()
    for name, params in steps:
        r = runner.execute(name, params, session=s, live=False, env=env)
        assert r.status == "planned", (name, params, r.error)
        ops |= {m.group(1) for q in r.requests for m in [re.search(r"\[(\w+\.\w+), ", q["request"])] if m}
    return ops


def test_route_variants_and_new_actions_reach_the_70_endpoints_through_the_guards(env):
    """The addressing parameters (by, address, mode, what, service, source) and the new tools plan every one of the 70
    endpoints in dry sessions: control-developers for everything that creates no currency, rtpe-ec for currency codes."""
    s = sessions.Session.open("qa2", live=False, env=env)
    t = s.tag
    d, lt, l2, pm = f"{t}_D", f"{t}_L", f"{t}_L2", f"{t}_PM"
    rec = {"table": lt, "dimension": d, "nodes": ["1"], "values": [10]}
    steps = [("create_dimension", {"name": d, "levels": ["L1", "L2"]}),
             ("add_nodes", {"dimension": d, "level": "L1", "names": ["P1"]}),
             ("add_nodes", {"dimension": d, "level": "L2", "names": ["1", "2"], "parent_level": "L1", "parents": ["P1"]}),
             *[("add_nodes", {"dimension": d, "dimension_route": True, "names": ["X"], "single": single, "by": by})
               for single in (False, True) for by in ("name", "id")],
             ("create_hierarchy", {"dimension": d, "name": f"{t}_H", "levels": ["L2"]}),
             *[("update_hierarchy_levels", {"name": f"{t}_H", "levels": ["L2"], "by": by}) for by in ("name", "id")],
             ("read_dimension", {"name": d, "list": ["index"], "resolve": [{"dimension": d, "node": "1"}]}),
             ("create_lookup_table", {"name": lt, "dimension": d, "level": "L2"}),
             ("create_lookup_table", {"name": l2, "dimension": d, "level": "L2"}),
             ("load_lookup_records", {**rec, "by": "name"}),
             *[("load_lookup_records", {**rec, "mode": "single_scope", "by": by}) for by in ("name", "id")],
             *[("load_lookup_records", {**rec, "mode": "create", "single": single, "by": by})
               for single in (False, True) for by in ("name", "id")],
             ("retrieve_lookup_records", {"table": lt, "dimension": d, "nodes": ["1"], "by": "id"}),
             *[("retrieve_lookup_records", {"table": lt, "dimension": d, "nodes": ["1"], "by": by, "access_level": f"exact;{d}=L2"})
               for by in ("name", "id")],
             ("delete_lookup_records", {"table": lt, "dimension": d, "nodes": ["1"], "by": "id"}),
             *[("read_lookup_table", {"table": lt, "by": by}) for by in ("name", "id")],
             *[("update_lookup_table", {"table": lt, "dimension": d, "level": "L2", "what": what, "by": by})
               for what in ("definition", "access_sequence") for by in ("name", "id")],
             ("create_link", {"name": f"{t}_K", "table": lt}),
             *[("update_link", {"link": f"{t}_K", "table": l2, "by": by}) for by in ("name", "id")],
             ("read_lookup_table", {"link": f"{t}_K", "by": "id"}),
             ("delete_link", {"name": f"{t}_K", "by": "id"}),
             ("delete_lookup_table", {"name": l2, "by": "id"}),
             ("create_pricing_method", {"name": pm, "lookups": [lt]}),
             ("read_pricing_method", {"name": pm, "by": "id", "version": "latest"}),
             ("read_pricing_method", {"name": pm, "version": "1"}),
             *[("evaluate_price_items", {"method": pm, "dimension": d, "nodes": ["1"], "mode": mode, "by": "id"})
               for mode in ("single", "debug", "supporting_info")],
             ("update_pricing_method", {"name": pm, "formula": "2", "by": "id"}),
             ("rename_pricing_method", {"name": pm}),
             ("formula_catalog", {}), ("read_evaluation_configuration", {}), ("scale_request", {}),
             ("bff_dimension", {"dimension": d, "by": "id"}),
             ("bff_dimension", {"dimension": d, "node": "1", "by": "id"}),
             ("bff_dimension", {"dimension": d, "node": "1", "address": {"dimension": "id"}}),
             ("bff_dimension", {"dimension": d, "node": "1", "address": {"node": "id"}}),
             *[("bff_lookups", {"table": lt, "by": by, "dimension": d, "nodes": ["1"]}) for by in ("name", "id")],
             ("bff_evaluate_debug", {"method": f"{pm}_R", "dimension": d, "nodes": ["1"], "by": "id"}),
             *[("whoami", {"source": source}) for source in ("prontoui", "uom")],
             *[(tool, {"service": "uom"}) for tool in ("bff_menus", "bff_resources", "bff_version")],
             ("create_uom_category", {}), ("create_uom_units", {"category": f"{t}_CAT", "count": 1}),
             ("update_uom", {"category": f"{t}_CAT"}), ("update_uom", {"unit": f"{t}_U1"}),
             ("delete_pricing_method", {"name": f"{pm}_R", "by": "id"})]
    planned = _planned_ops(s, steps, env)
    ec = sessions.Session.open("qa2", service_account="rtpe-ec", live=False, env=env)
    planned |= _planned_ops(ec, [("upsert_currency", {"count": 2}),
                                 ("upsert_currency_pair", {"base": f"{ec.tag}_C2", "quotes": [f"{ec.tag}_C1"], "deprecated": True}),
                                 ("upsert_currency_code", {"currency": f"{ec.tag}_C1"}),
                                 ("read_currency", {"code": f"{ec.tag}_K", "what": "code"})], env)
    want = {f"{svc}.{op}" for svc, ops in GAP_2026_12_01.items() for op in ops.split()}
    assert len(want) == 70 and sorted(want - planned) == []
    assert s.ledger().find("pricing_method", f"{pm}_R", include_gone=True) is not None  # the ledger followed the rename


class FakeVariants(FakeRtpe):
    """FakeRtpe plus the routes of 2026-12-01: method ids, rename and delete by id; configuration reads (the credential
    list answers each credential with its value); the scale routes (documented errors); the dimension-level node creates
    (400 DIM-001207 unless node_create_status says otherwise); single-record creates (400 HVS-004047); currency codes;
    the BFF /user (personal details)."""

    def __init__(self, credentials=None, node_create_status=400):
        super().__init__()
        self.ids, self.codes = {}, {}
        self.credentials = credentials
        self.node_create_status = node_create_status

    def __call__(self, request):
        path = unquote(request.url.raw_path.decode()).split("?")[0]
        host, method, p = request.url.host.split(".")[0].replace("-pps", ""), request.method, path[len("/api"):]
        if path == "/api/login/oauth2/token":
            return super().__call__(request)
        body = json.loads(request.content) if request.content and "json" in request.headers.get("content-type", "") else None

        def answer(status, data=None):
            self.sent.append((method, host, path))
            return httpx.Response(status, json=data) if data is not None else httpx.Response(status)

        if host == "evaluation":
            if method == "POST" and p == "/method":
                self.methods[body["name"]], self.ids[body["name"]] = body, f"pm-{len(self.ids) + 1}"
                return answer(201, {"id": self.ids[body["name"]], "name": body["name"]})
            m = re.fullmatch(r"/method/name/([^/]+)", p)
            if m and method == "GET" and m.group(1) in self.methods:
                return answer(200, {"id": self.ids[m.group(1)], "name": m.group(1), "elements": self.methods[m.group(1)]["elements"]})
            m = re.fullmatch(r"/method/id/([^/]+)(/name)?", p)
            if m:
                name = next((n for n, i in self.ids.items() if i == m.group(1)), None)
                if name is None:
                    return answer(404, {"errorID": "EVAL-011001"})
                if method == "PUT" and m.group(2):
                    new = request.content.decode()
                    self.methods[new], self.ids[new] = self.methods.pop(name), self.ids.pop(name)
                    return answer(204)
                if method == "DELETE":
                    self.methods.pop(name), self.ids.pop(name)
                    return answer(204)
                if method == "GET" and not m.group(2):
                    return answer(200, {"id": m.group(1), "name": name, "elements": self.methods[name]["elements"]})
            configuration = {"/configure/credential": (200, self.credentials),
                             "/configure/preprocessor": (200, {"names": ["PM_OF_SOMEONE"]}),
                             "/configure/iteration-limits": (404, {"errorID": "EVAL-016011", "errorMessage": "not configured"}),
                             "/configure/post-conversion": (200, {"onError": "IGNORE", "enabled": {"default": False}}),
                             "/configure/rate-throttling": (200, {"tenantId": "t-1", "enabled": True, "lenient": False,
                                                                  "itemsPerMinuteLimit": 9, "itemsPerMinuteLimits": [{"appId": "a"}]})}
            if p in configuration:
                return answer(*configuration[p])
            m = re.fullmatch(r"/scale/name/([^/]+)(/batch|/default)?", p)
            if m:
                if m.group(2) == "/batch":
                    return answer(200, {"scales": [{"error": {"errorID": "EVAL-018002"}}]})
                return answer(404, {"errorID": "EVAL-018001"})
        if host == "dimension" and method == "POST" and re.fullmatch(r"/dimensions/(name|id)/[^/]+/nodes(/batch)?", p):
            if self.node_create_status == 400:
                return answer(400, {"errorID": "DIM-001207", "errorMessage": "the URI must include the parent aspect"})
            return answer(self.node_create_status, {"nodes": []})
        if host == "lookup" and method == "POST" and re.fullmatch(r"/table/(name|id)/[^/]+/data(/batch)?", p):
            return answer(400, {"errorID": "HVS-004047", "errorMessage": "Single record updates are not enabled"})
        if host == "conversion":
            if method == "POST" and p == "/currency/upsert":
                self.currencies.update({c["id"]: c for c in body["currencies"]})
                return answer(200, {})
            if method == "POST" and p == "/currency/code/upsert":
                self.codes.update({c["code"]: c for c in body["codes"]})
                return answer(200, body)
            m = re.fullmatch(r"/currency/code/([^/]+)", p)
            if m and method == "GET":
                return answer(200, self.codes[m.group(1)]) if m.group(1) in self.codes else answer(404, {"errorID": "CONV-1"})
            if method == "GET" and p == "/currency/code":
                return answer(200, list(self.codes.values()))
        if host == "rtpe" and p == "/user":
            return answer(200, {"tenantId": "16ec632f-7bb3-4b3d-8af8-d332088b9f2d", "email": "someone@example.com",
                                "firstName": "Someone"})
        return super().__call__(request)


@pytest.mark.parametrize("credentials", [
    {"credentials": [{"name": "API_OF_SOMEONE", "value": "SECRET-VALUE-1"}, {"name": "${tag}_CR", "value": "SECRET-VALUE-2"}]},
    [{"name": "API_OF_SOMEONE", "value": "SECRET-VALUE-1", "updatedBy": "x"}, {"name": "${tag}_CR", "value": "SECRET-VALUE-2"}],
    {"API_OF_SOMEONE": "SECRET-VALUE-1", "${tag}_CR": "SECRET-VALUE-2"}])
def test_evaluation_configuration_keeps_names_and_counts_never_a_value(env, isolated_runs, credentials):
    s = sessions.Session.open("qa2", live=True, env=env)
    shaped = json.loads(json.dumps(credentials).replace("${tag}", s.tag))
    fake = FakeVariants(credentials=shaped)
    result = live(fake, s, "read_evaluation_configuration", {}, env)
    assert result.status == "ok", (result.error, result.checks)
    assert result.outputs["credentials"] == {"count": 2, "own": [f"{s.tag}_CR"]}
    assert result.outputs["preprocessors"] == {"count": 1, "own": []}
    assert result.outputs["iteration_limits"] == "not configured"  # 404 EVAL-016011: documented, the check passes
    assert result.outputs["rate_throttling"]["app_limits"] == 1 and "tenantId" not in result.outputs["rate_throttling"]
    written = json.dumps(result.as_dict()) + "".join(p.read_text(encoding="utf-8") for p in (isolated_runs / "runs").rglob("*")
                                                       if p.is_file())
    assert "SECRET-VALUE" not in written and "API_OF_SOMEONE" not in written


def test_documented_refusals_and_error_paths_are_known_and_a_2xx_is_a_finding(env):
    """Dimension-level node creates (400 DIM-001207), single-record creates (400 HVS-004047: nothing written) and the
    scale routes (no component exists) are the documented answers the tools expect; a dimension-level create that
    answered 2xx would be a finding (recorded, so the dimension's delete removes it)."""
    fake = FakeVariants()
    s = sessions.Session.open("qa2", live=True, env=env)
    for name, params in [("create_dimension", {"levels": ["L1"]}),
                         ("add_nodes", {"dimension": "${tag}_D", "level": "L1", "names": ["1"]}),
                         ("create_lookup_table", {"dimension": "${tag}_D", "level": "L1"})]:
        assert live(fake, s, name, params, env).status == "ok", name
    probe = live(fake, s, "add_nodes", {"dimension": "${tag}_D", "dimension_route": True, "names": ["X1"]}, env)
    assert probe.status == "ok" and probe.outputs["known"] == "dimension-node-create-needs-level" and not probe.created
    created = live(fake, s, "load_lookup_records", {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["1"], "values": [5],
                                                     "mode": "create", "by": "name"}, env)
    assert created.status == "ok" and created.outputs["refused_known"] == ["1"] and not created.created
    assert any(c["check"] == "create:nothing_written" and c["ok"] for c in created.checks)
    scale = live(fake, s, "scale_request", {}, env)
    assert scale.status == "ok" and scale.outputs["batch"]["status"] == 200 and "documented error path" in scale.notes[0]
    finding = FakeVariants(node_create_status=201)
    finding.dims = fake.dims
    made = live(finding, s, "add_nodes", {"dimension": "${tag}_D", "dimension_route": True, "single": True, "names": ["X2"]}, env)
    assert made.status == "fail" and made.created and made.created[0]["kind"] == "nodes"


def test_a_renamed_method_keeps_its_id_and_the_ledger_and_cleanup_follow_it(env):
    fake = FakeVariants()
    s = sessions.Session.open("qa2", live=True, env=env)
    assert live(fake, s, "create_pricing_method", {"elements": [{"kind": "constant", "value": 1}]}, env).status == "ok"
    renamed = live(fake, s, "rename_pricing_method", {"name": "${tag}_PM"}, env)
    assert renamed.status == "ok" and renamed.outputs["renamed"] == {f"{s.tag}_PM": f"{s.tag}_PM_R"}
    assert [r["cleanup"]["params"] for r in s.ledger().pending()] == [{"name": f"{s.tag}_PM_R"}]
    read = live(fake, s, "read_pricing_method", {"name": "${tag}_PM_R", "by": "id"}, env)
    assert read.status == "ok" and read.outputs["id"] == "pm-1"
    fake.sent.clear()
    gone = live(fake, s, "delete_pricing_method", {"name": "${tag}_PM_R", "by": "id"}, env)
    assert gone.status == "ok" and ("DELETE", "evaluation", "/api/method/id/pm-1") in fake.sent


def test_a_lookup_create_refusal_leaves_a_loaded_key_unchanged(env):
    """400 HVS-004047 on a key this session already loaded: nothing written means the key keeps its value (qa2
    2026-12-01: the check expected an empty key and failed although the service had written nothing)."""
    fake = FakeVariants()
    s = sessions.Session.open("qa2", live=True, env=env)
    for name, params in [("create_dimension", {"levels": ["L1"]}),
                         ("add_nodes", {"dimension": "${tag}_D", "level": "L1", "names": ["1"]}),
                         ("create_lookup_table", {"dimension": "${tag}_D", "level": "L1"}),
                         ("load_lookup_records", {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["1"], "values": [10]})]:
        assert live(fake, s, name, params, env).status == "ok", name
    refused = live(fake, s, "load_lookup_records", {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["1"], "values": [13],
                                                     "mode": "create", "single": True}, env)
    assert refused.status == "ok" and refused.outputs["refused_known"] == ["1"]
    assert any(c["check"] == "create:nothing_written" and c["ok"] and "'10'" in c["detail"] for c in refused.checks)


def test_currency_codes_run_only_on_rtpe_ec_one_per_session_and_stay_as_accepted_leftovers(env):
    """User decision 2026-11-30 (restated 2026-12-01): currency codes only on RTPE-EC in qa2; each session leaves exactly
    one code, <tag>_K, which the leftover check accepts as permanent on the session ledger's evidence."""
    from rtpe_qa import leftovers

    fake = FakeVariants()
    cd = sessions.Session.open("qa2", live=True, env=env)
    refused = live(fake, cd, "upsert_currency_code", {"currency": "CURR1"}, env)
    assert refused.status == "refused" and "restricted" in refused.error and not fake.sent
    s = sessions.Session.open("qa2", service_account="rtpe-ec", live=True, env=env)
    assert live(fake, s, "upsert_currency", {"count": 2}, env).status == "ok"
    assert live(fake, s, "upsert_currency_pair", {"base": "${tag}_C1", "quotes": ["${tag}_C2"]}, env).status == "ok"
    fetched = live(fake, s, "fetch_conversions", {"pairs": ["${tag}_C1/${tag}_C2"], "expected": {"${tag}_C1/${tag}_C2": "1/2"}}, env)
    assert fetched.status == "ok" and fetched.checks[0]["check"] == f"rate:{s.tag}_C1/{s.tag}_C2"  # ${tag} in keys too
    code = live(fake, s, "upsert_currency_code", {"currency": "${tag}_C1"}, env)
    assert code.status == "ok" and code.outputs["code"] == f"{s.tag}_K"
    again = live(fake, s, "upsert_currency_code", {"currency": "${tag}_C1"}, env)
    assert again.status == "refused" and "one currency code" in again.error
    assert live(fake, s, "read_currency", {"code": "${tag}_K", "what": "code"}, env).outputs["code"]["currency"] == f"{s.tag}_C1"
    rep = runner.close(s, live=True, env=env, http=Http(dry_run=False, transport=httpx.MockTransport(fake)), **NOSLEEP)
    assert rep["leftovers"]["found"] == [] and rep["cleanup"]["failed"] == []
    assert list(rep["leftovers"]["accepted_permanent"]) == [f"{s.tag}_K"]
    assert f"{s.tag}_K" in leftovers.accepted(s.tag, [f"{s.tag}_K"], account="rtpe-ec", realm="staging")
    assert leftovers.accepted(s.tag, [f"{s.tag}_K"], account="rtpe-ec2", realm="staging") == {}


def test_whoami_on_a_user_route_shows_ids_and_keys_never_personal_details(env):
    s = sessions.Session.open("qa2", live=True, env=env)
    result = live(FakeVariants(), s, "whoami", {"source": "prontoui"}, env)
    assert result.status == "ok" and result.outputs["identity"] == {"tenantId": "16ec632f-7bb3-4b3d-8af8-d332088b9f2d"}
    assert result.outputs["keys"] == ["email", "firstName", "tenantId"]
    assert "someone@example.com" not in json.dumps(result.as_dict()) and "Someone" not in json.dumps(result.as_dict())