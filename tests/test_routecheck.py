"""Routing: which cluster serves an entrance (catalog/serving.yaml), the load budgets that follow it, and the route check
(marker burst, analysis of recorded counter series, recording). Nothing here reaches a real service or Prometheus."""

import json
import re
from types import SimpleNamespace

import httpx
import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rtpe_qa import capacity, load, routecheck, routing
from rtpe_qa.auth import TokenProvider
from rtpe_qa.generic import GenericClient
from rtpe_qa.http import Http
from rtpe_qa.observability.prometheus import PromError
from rtpe_qa.protected import DataGuard
from rtpe_qa.sweep import Unresolved
from rtpe_qa.target import GuardError, resolve_target

TAG = "QA202612011800ROUT"
MEASURED = {"local": {"staging/PODPPS": {"cluster": "qa1s1", "namespace": "podppss1", "verified_utc": "2026-12-01T17:30:00+00:00",
                                         "run": "QA202612011730ABCD", "services": {}}}}


@pytest.fixture()
def key_path(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "privatekey.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(path)


@pytest.fixture()
def measured(monkeypatch):
    """catalog/serving.yaml as measured from this computer: the qa2 PODPPS hosts land on the qa1s1 cluster."""
    monkeypatch.delenv("TF_BUILD", raising=False)
    monkeypatch.delenv("RTPE_QA_ORIGIN", raising=False)
    monkeypatch.setattr(routing, "_entrances", lambda origin_: MEASURED.get(origin_, {}))


def _dry_client(realm="qa2", namespace="PODPPS"):
    target = resolve_target(realm, suite="load", namespace=namespace, dataset="dataset1", env={})
    http = Http(dry_run=True)
    return GenericClient(target, http, TokenProvider(target, http, dry_run=True), guard=DataGuard(TAG))


def _ec_client(account="rtpe-ec", namespace="PODPPS"):
    target = resolve_target("qa2", suite="heavy", namespace=namespace, service_account=account, env={})
    http = Http(dry_run=True)
    return GenericClient(target, http, TokenProvider(target, http, dry_run=True), guard=DataGuard(TAG))


def test_route_check_marks_a_tenant_without_dataset1_with_items_of_its_own_lists():
    """Coordinator 2026-12-02: the RTPE-EC accounts hold no dataset. One read of each own list picks the marker's item
    (never a dataset1 value); a list that gives none leaves the run-tagged 404 marker alone."""
    client = _ec_client()
    with pytest.raises(GuardError, match="does not hold dataset1"):
        routecheck.plan(client, services=None, rate=None, duration=None, dataset="dataset1")
    dry = routecheck.plan(client, services=["conversion", "dimension"], rate=None, duration=None, dataset=routecheck.OWN)
    assert dry.own["dimension"]["picked"] == "<dimName from dimension.listDimensions>" and dry.own["dimension"]["reads"] == 0
    lists = {"currencyList": {"currencies": [{"id": "QA202611300101ABCD_K"}, {"id": "EUR"}]},
             "listDimensions": [{"name": "QA202612010101WXYZ_DIM"}],  # only a run-tagged one: still the tenant's own
             "getAll_3": {"meta": {}, "data": []}}                    # empty
    reads = []

    def fetch(service, op_id, query):
        reads.append((op_id, query))
        if op_id == "getAllIdAndNames":
            raise Unresolved("lookup.getAllIdAndNames -> HTTP 503")
        return lists[op_id]

    p = routecheck.plan(client, services=["conversion", "dimension", "evaluation", "lookup"], rate=None, duration=None,
                        dataset=routecheck.OWN, fetch=fetch)
    assert reads == [("currencyList", {}), ("listDimensions", {}), ("getAll_3", {"pageSize": "20"}), ("getAllIdAndNames", {})]
    assert (p.own["conversion"]["picked"], p.own["dimension"]["picked"]) == ("EUR", "QA202612010101WXYZ_DIM")
    assert p.own["evaluation"]["picked"] is None and "no item" in p.own["evaluation"]["why"]
    assert p.own["lookup"]["picked"] is None and "HTTP 503" in p.own["lookup"]["why"] and p.own["lookup"]["reads"] == 1
    urls = {e.key: e.variants[0].url for es in p.markers.values() for e in es}
    assert urls["conversion.currencyOne"].endswith("/currency/id/EUR")
    assert {k for k in urls if k.startswith(("evaluation", "lookup"))} == {"evaluation.getByName#404",
                                                                           "lookup.getTableMetadataByName#404"}
    assert not any(v in url for url in urls.values() for v in ("CURR1", "DIM1", "PM1", "LOOKUP1"))
    assert "own lists (one GET each before the burst):" in p.describe()


def test_own_lists_never_read_a_known_failure_of_the_tenant():
    """Control Developers' GET /table is a known 500 (lookup-list-500-control-developers): not read, the 404 alone."""
    reads = []
    p = routecheck.plan(_dry_client(), services=["lookup", "dimension"], rate=None, duration=None, dataset=routecheck.OWN,
                        fetch=lambda s, op, q: reads.append(op) or [{"name": "DIM1"}])
    assert reads == ["listDimensions"] and "lookup-list-500-control-developers" in p.own["lookup"]["why"]
    assert [e.key for e in p.markers["lookup"]] == ["lookup.getTableMetadataByName#404"]
    assert p.own["lookup"]["reads"] == 0 and p.own["dimension"]["reads"] == 1


def test_the_origin_and_the_serving_cluster_of_an_entrance(measured, monkeypatch):
    assert routing.origin({}) == "local" and routing.origin({"TF_BUILD": "True"}) == "ado"
    assert routing.origin({"RTPE_QA_ORIGIN": "ado"}) == "ado"
    with pytest.raises(ValueError):
        routing.origin({"RTPE_QA_ORIGIN": "elsewhere"})
    srv = routing.serving("staging", "PODPPS")
    assert (srv.cluster, srv.namespace, srv.kind, srv.prometheus, srv.capacity_realm, srv.measured) == \
        ("qa1s1", "podppss1", "PODPPS", "qa1s1", "qa1s1", True)
    assert routing.serving("staging", "POD", "uom").entrance == "staging/PODPPS"  # one host for both namespaces
    nominal = routing.serving("staging", "POD")
    assert (nominal.cluster, nominal.namespace, nominal.measured) == ("qa2usc", "pod", False) and "nominal" in nominal.basis
    monkeypatch.setenv("TF_BUILD", "True")  # an ADO agent: nothing measured from there yet
    assert routing.serving("staging", "PODPPS").cluster == "qa2usc"


def test_load_budgets_follow_the_serving_cluster_and_the_dry_run_says_which(measured, monkeypatch):
    """Coordinator 2026-12-01: from this network the qa2 hosts use qa1s1's capacity (dimension podppss1 starts at 6 rps
    with a ceiling of 18.9; evaluation starts at 23)."""
    client = _dry_client()
    dim = load.plan_load(client, "short", workload="reads-dimension-dataset1", rate=None, base=None, duration=None, testid=TAG)
    assert (dim.budget_start, dim.limit_rps) == (6.0, 18.9)
    assert "budget from      : capacity of qa1s1 podppss1" in dim.describe()
    ev = load.plan_load(client, "short", workload="reads-evaluation-dataset1", rate=None, base=None, duration=None, testid=TAG)
    assert (ev.budget_start, ev.limit_rps) == (23.0, 231.5)
    with pytest.raises(GuardError, match="above the budget ceiling of 18.9 rps of capacity of qa1s1 podppss1"):
        capacity.check_rate(client.target, "dimension", 20)
    assert "served by        : qa1s1 podppss1" in client.target.describe()
    monkeypatch.setenv("TF_BUILD", "True")  # from an ADO agent, nothing measured: the realm's own cluster
    nominal = load.plan_load(client, "short", workload="reads-dimension-dataset1", rate=None, base=None, duration=None, testid=TAG)
    assert (nominal.budget_start, nominal.limit_rps) == (1.0, 219.5) and "qa2usc podpps" in nominal.budget_from


def test_route_check_plan_caps_each_service_at_the_lowest_ceiling_it_could_land_on():
    p = routecheck.plan(_dry_client(), services=None, rate=None, duration=None, dataset="dataset1")
    rates = {s: r["rate_rps"] for s, r in p.rates.items()}
    assert rates == {"conversion": 5.0, "dimension": 5.0, "evaluation": 1.5, "lookup": 1.0, "uom": 5.0, "prontoui": 5.0}
    assert p.total_rps == 22.5 and len(p.slot_list) == 45 and p.entrance == "staging/PODPPS"
    assert "1.3 = the lowest budget ceiling, qa1s1 pods1" in p.rates["lookup"]["why"]
    keys = {e.key for es in p.markers.values() for e in es}
    assert "dimension.getDimensionMetadata_1#404" in keys and all(TAG in e.variants[0].url for e in p.markers["lookup"]
                                                                    if e.marker_404)
    assert all(e.variants[0].operation.method == "GET" for e in p.slot_list)  # read-only
    first = [e.service for e in p.slot_list[:6]]
    assert len(set(first)) > 3  # the services are interleaved, not sent one after the other
    pod = routecheck.plan(_dry_client(namespace="POD"), services=None, rate=2, duration="1m", dataset="dataset1")
    assert set(pod.services) == {"conversion", "dimension", "evaluation", "lookup"} and set(pod.skipped) == {"uom", "prontoui"}
    assert pod.entrance == "staging/POD" and pod.rates["conversion"]["rate_rps"] == 2.0
    with pytest.raises(GuardError, match="at most 120 s"):
        routecheck.plan(_dry_client(), services=["dimension"], rate=None, duration="3m", dataset="dataset1")


def test_route_check_sends_a_verified_marker_and_counts_what_reached_each_service(key_path, tmp_path):
    calls, seen = [], []

    def handler(request):
        seen.append((request.url.host, request.url.path))
        if request.url.path.endswith("_ROUTE"):
            return httpx.Response(404, json={"errorID": "X-404"})
        if request.url.path == "/api/resources":
            return httpx.Response(200, json={"resources": {"k": "v" * 1000}})
        return httpx.Response(200, json={"name": "x"})

    target = resolve_target("qa2", suite="load", dataset="dataset1", env={})

    def wrapped(request):
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        return handler(request)

    http = Http(dry_run=False, transport=httpx.MockTransport(wrapped))
    client = GenericClient(target, http, TokenProvider(target, http, dry_run=False, key_path=key_path), guard=DataGuard(TAG))
    p = routecheck.plan(client, services=["dimension", "uom"], rate=None, duration="2m", dataset="dataset1")

    def k6(cmd, env, cwd):
        calls.append({"cmd": cmd, "env": env})
        targets = json.loads(open(next(c for c in cmd if c.startswith("TARGETS_FILE="))[len("TARGETS_FILE="):], encoding="utf-8").read())
        metrics = {"http_reqs": {"count": 1200, "rate": 10}, "rtpe_ok": {"value": 1}, "dropped_iterations": {"count": 0}}
        for t in targets:
            metrics[f"rtpe_op_{t['metric']}_ms"] = {"count": {"uom_getResources": 600}.get(t["metric"], 300)}
            metrics[f"rtpe_op_{t['metric']}_ok"] = {"value": 1}
        summary = next(cmd[i + 1] for i, c in enumerate(cmd) if c == "--summary-export")
        with open(summary, "w", encoding="utf-8") as handle:
            json.dump({"metrics": metrics}, handle)
        return SimpleNamespace(returncode=0)

    p.own["dimension"] = {"list": "dimension.listDimensions (GET /dimensions)", "picked": "D", "reads": 1}
    burst = routecheck.send(p, client, run_dir=tmp_path / TAG, env={}, runner=k6)
    assert len(seen) == 3  # the verification pass: every marker once
    # k6 600 + the verification pass 2 + the own list read just before the burst 1
    assert burst["sent"]["dimension"] == {"requests": 603, "404": 301, "bytes": burst["sent"]["dimension"]["bytes"]}
    assert burst["sent"]["uom"]["requests"] == 601 and burst["sent"]["uom"]["bytes"] > 600 * 1000
    (call,) = calls
    stages = json.loads(next(c for c in call["cmd"] if c.startswith("STAGES="))[len("STAGES="):])
    assert stages == [{"target": 600, "duration": "2m"}]  # 10 rps: dimension 5 + uom 5, constant
    targets = (tmp_path / TAG / "targets.json").read_text(encoding="utf-8")
    assert "t" * 40 not in targets and call["env"]["RTPE_TOKEN_UOM"] == "t" * 40  # tokens only through the environment
    uom = [t for t in json.loads(targets) if t["service"] == "uom"]
    assert uom and all(v["headers"]["Accept-Encoding"] == "identity" for t in uom for v in t["variants"])


class RecordedProm:
    """Recorded counter series per namespace: (baseline values, value of the counted window). Unlisted namespaces stay at
    their usual level, so they do not move."""

    def __init__(self, moved: dict[tuple[str, str], float], usual=None):
        self.moved = moved
        self.usual = usual or {"requests": [300, 310, 296, 305, 290, 302, 299, 303, 301, 298, 304, 297, 300],
                               "get": [280, 290, 276, 285, 270, 282, 279, 283, 281, 278, 284, 277, 280],
                               "4xx": [0, 1, 0, 0, 2, 0, 1, 0, 0, 1, 0, 0, 0],
                               "net_tx": [6.0e6, 6.3e6, 5.8e6, 6.1e6, 5.9e6, 6.2e6, 6.0e6, 6.1e6, 5.9e6, 6.0e6, 6.2e6, 5.8e6, 6.0e6]}
        self.queries = []

    def range(self, query, start, end, step):
        self.queries.append(query)
        assert "increase(" not in query  # raw counter values: the windows are differences
        counter = ("get" if "get_requests_count" in query else "4xx" if "4xx_responses" in query
                   else "net_tx" if "network_transmit" in query else "requests")
        step_s = int(step.rstrip("s"))
        points = list(range(int(start), int(end) + 1, step_s))
        out = []
        for ns in re.search(r'namespace=~"([^"]+)"', query).group(1).split("|"):
            total = 1_000_000.0  # a counter that started long ago
            values = [[points[0], str(total)]]
            for i, t in enumerate(points[1:]):
                inc = self.usual[counter][i % len(self.usual[counter])]
                if t == int(end):
                    inc = (300 if counter in ("requests", "get") else (0 if counter == "4xx" else 6.0e6)) \
                        + self.moved.get((ns, counter), 0)
                total += inc
                values.append([t, str(total)])
            out.append({"metric": {"namespace": ns}, "values": values})
        return out


def _burst(sent, end=1764612000.0):
    return {"testid": TAG, "origin": "local", "entrance": "staging/PODPPS",
            "burst": {"start_epoch": end - 130, "end_epoch": end, "start_utc": "2026-12-01T17:58:00+00:00",
                      "end_utc": "2026-12-01T18:00:10+00:00", "sent": sent}}


def test_route_check_finds_the_cluster_whose_counters_received_the_marker_and_records_it(tmp_path):
    sent = {"dimension": {"requests": 602, "404": 301, "bytes": 0}, "lookup": {"requests": 598, "404": 299, "bytes": 0},
            "uom": {"requests": 601, "404": 0, "bytes": 48_000_000}}
    moved = {("podppss1", "requests"): 600, ("podppss1", "get"): 600, ("podppss1", "4xx"): 300, ("podppss1", "net_tx"): 50e6}
    prom = RecordedProm(moved)
    data = _burst(sent)
    data["analysis"] = a = routecheck.analyze(data, {"qa1s1": prom, "staging": RecordedProm({})}, busy=[])
    assert a["conclusive"] and a["entrance"] == "qa1s1/podppss1"
    assert a["served"] == {"dimension": "qa1s1/podppss1", "lookup": "qa1s1/podppss1", "uom": "qa1s1/podppss1"}
    dim = a["services"]["dimension"]
    assert dim["verdict"] == "serves" and "served by qa1s1 podppss1" in dim["text"]
    flat = [c for c in dim["candidates"] if c["namespace"] != "podppss1"]
    assert len(flat) == 3 and all(c["requests"]["verdict"] == "flat" for c in flat)
    assert a["services"]["uom"]["signal"].startswith("transmitted bytes")
    assert all('pod=~"dimension-service-.*"' in q or "lookup" in q or "uom" in q for q in prom.queries)
    assert len(a["baseline_ends_utc"]) == 6 and "served by qa1s1 podppss1" in routecheck.format_analysis(data)
    only_net = routecheck.analyze({**_burst({"uom": sent["uom"]})}, {"qa1s1": RecordedProm(moved), "staging": RecordedProm({})},
                                  busy=[])  # a burst of the own-host services alone (uom, prontoui) is conclusive too
    assert only_net["conclusive"] and only_net["entrance"] == "qa1s1/podppss1"

    path = tmp_path / "serving.yaml"
    cd, ec = routing.default_tenant(), "d4b397ad-4a63-4dc7-83f3-af27853ffa53"
    data.update(account="control-developers", tenant_id=cd)  # the measurement holds for the tenant of the marker's account

    def stored(tenant=cd):
        return yaml.safe_load(path.read_text(encoding="utf-8"))["origins"]["local"]["entrances"]["staging/PODPPS"]["tenants"][tenant]

    routecheck.record_result(data, path)
    entry = stored()
    assert (entry["cluster"], entry["namespace"], entry["run"], entry["account"]) == ("qa1s1", "podppss1", TAG, "control-developers")
    assert entry["services"]["uom"] == "qa1s1/podppss1" and entry["history"] == [] and entry["tenant"].startswith("Control Developers")
    routecheck.record_result(data, path)  # a re-analysis of the same run replaces its entry
    same = stored()
    assert same["run"] == TAG and same["history"] == []
    routecheck.record_result({**data, "testid": "QA202612011900ABCD"}, path)
    again = stored()
    assert again["run"] == "QA202612011900ABCD" and again["history"][0]["run"] == TAG  # the previous measurement is kept
    routecheck.record_result({**data, "testid": "QA202612020200ECEC", "account": "rtpe-ec", "tenant_id": ec,
                              "analysis": {**a, "entrance": "qa2usc/podpps"}}, path)  # another tenant: its own entry
    assert stored(ec)["cluster"] == "qa2usc" and stored()["run"] == "QA202612011900ABCD"
    # 2026-12-02: the RTPE-EC accounts share a tenant, not an environment: the entry keeps each environment's measurement
    ec2_env = routing.environment_of("rtpe-ec2")
    routecheck.record_result({**data, "testid": "QA202612020210ECE2", "account": "rtpe-ec2", "tenant_id": ec,
                              "environment_id": ec2_env, "analysis": {**a, "entrance": "qa2usc/podpps"}}, path)
    entry = stored(ec)
    assert (entry["account"], entry["environment"], entry["history"][0]["run"]) == ("rtpe-ec2", ec2_env, "QA202612020200ECEC")
    assert {e["account"]: e["run"] for e in entry["environments"].values()} == {"rtpe-ec": "QA202612020200ECEC",
                                                                                "rtpe-ec2": "QA202612020210ECE2"}
    assert set(stored()["environments"]) == {routing.environment_of("control-developers")}  # from the account's catalog entry


def test_a_service_a_tenants_route_checks_never_sent_stays_unmeasured_for_it(tmp_path, monkeypatch):
    """2026-12-02: the RTPE-EC route-checks sent only the four services with request counters. uom and prontoui (their own
    hosts) stay unmeasured for RTPE-EC (stricter budget), and Control Developers' four-service control keeps the uom and
    prontoui results of its earlier six-service route-check, with that run."""
    path, cd, ec = tmp_path / "serving.yaml", routing.default_tenant(), "d4b397ad-4a63-4dc7-83f3-af27853ffa53"
    six = {s: "qa1s1/podppss1" for s in ("conversion", "dimension", "evaluation", "lookup", "uom", "prontoui")}
    four = {s: p for s, p in six.items() if s not in ("uom", "prontoui")}
    base = {"origin": "local", "entrance": "staging/PODPPS", "cluster": "qa1s1", "namespace": "podppss1", "how": "route-check"}
    routing.record({**base, "tenant_id": cd, "account": "control-developers", "run": "QA2026120117306UCX",
                    "verified_utc": "2026-12-01T17:33:04+00:00", "services": six}, path)
    routing.record({**base, "tenant_id": cd, "account": "control-developers", "run": "QA2026120202579SRR",
                    "verified_utc": "2026-12-02T02:59:10+00:00", "services": four}, path)
    routing.record({**base, "tenant_id": ec, "account": "rtpe-ec", "run": "QA202612020239N9PK", "cluster": "qa2usc",
                    "namespace": "podpps", "verified_utc": "2026-12-02T02:41:39+00:00",
                    "services": {s: "qa2usc/podpps" for s in four}}, path)
    stored = yaml.safe_load(path.read_text(encoding="utf-8"))["origins"]["local"]["entrances"]
    monkeypatch.setattr(routing, "_entrances", lambda o: stored if o == "local" else {})
    entry = stored["staging/PODPPS"]["tenants"][cd]
    assert entry["services"]["uom"] == "qa1s1/podppss1"
    assert entry["services_from"] == {"prontoui": "QA2026120117306UCX", "uom": "QA2026120117306UCX"}
    uom_cd = routing.serving("staging", "PODPPS", "uom", tenant=cd)
    assert (uom_cd.cluster, uom_cd.measured, uom_cd.run) == ("qa1s1", True, "QA2026120117306UCX") and "2026-12-01" in uom_cd.basis
    assert routing.serving("staging", "PODPPS", "lookup", tenant=cd).run == "QA2026120202579SRR"
    uom_ec = routing.serving("staging", "PODPPS", "uom", tenant=ec)
    assert (uom_ec.cluster, uom_ec.measured) == ("qa2usc", False) and "uom was not in RTPE-EC's route-checks" in uom_ec.basis
    assert routing.serving("staging", "PODPPS", "dimension", tenant=ec).measured
    assert len(capacity.budget("staging", "uom", "PODPPS", tenant=ec).stricter_of) == 2  # qa2usc's and qa1s1's: the lower


def test_a_tenants_measurement_holds_for_its_environments_until_they_differ(monkeypatch):
    """2026-12-02: rtpe-ec, rtpe-ec2 and rtpe-ec3 (one tenant, three environments) all landed on qa2usc through the qa2
    PODPPS hosts. While its environments agree, the tenant's measurement holds for each of them; if they differed, only
    for the environment measured. A run takes the route-check in force at its time (else the first one after it)."""
    ec = "d4b397ad-4a63-4dc7-83f3-af27853ffa53"
    e1, e2, e3 = (routing.environment_of(a) for a in ("rtpe-ec", "rtpe-ec2", "rtpe-ec3"))
    n9pk = {"account": "rtpe-ec", "cluster": "qa2usc", "namespace": "podpps", "run": "QA202612020239N9PK",
            "verified_utc": "2026-12-02T02:41:39+00:00"}
    owx2 = {**n9pk, "account": "rtpe-ec3", "run": "QA202612020252OWX2", "verified_utc": "2026-12-02T02:54:50+00:00"}
    agree = {"staging/PODPPS": {"tenants": {ec: {**owx2, "environments": {e1: n9pk, e3: owx2}, "history": [n9pk]}}}}
    monkeypatch.setattr(routing, "_entrances", lambda o: agree if o == "local" else {})
    s = routing.serving("staging", "PODPPS", tenant=ec, environment=e2)  # e2 not measured, but the environments agree
    assert (s.cluster, s.measured, s.run) == ("qa2usc", True, "QA202612020252OWX2")
    b = capacity.budget("staging", "evaluation", "PODPPS", tenant=ec, environment=e2)  # EC load in qa2: qa2usc's budget
    assert (b.start_rps, b.ceiling_rps, b.stricter_of) == (29.0, 106.3, ())
    assert routing.measured_at("staging", "PODPPS", ec, "2026-11-30T21:00:00+00:00")["run"] == "QA202612020239N9PK"
    assert routing.measured_at("staging", "PODPPS", ec, "2026-12-02T03:00:00+00:00")["run"] == "QA202612020252OWX2"
    assert routing.measured_at("staging", "POD", ec, "2026-12-02T03:00:00+00:00") is None  # no route-check of that entrance
    split = {"staging/PODPPS": {"tenants": {ec: {**owx2, "history": [n9pk], "environments": {
        e1: {**n9pk, "cluster": "qa1s1", "namespace": "podppss1"}, e3: owx2}}}}}
    monkeypatch.setattr(routing, "_entrances", lambda o: split if o == "local" else {})
    mine = routing.serving("staging", "PODPPS", tenant=ec, environment=e1)
    assert (mine.cluster, mine.measured) == ("qa1s1", True) and "this environment only" in mine.basis
    other = routing.serving("staging", "PODPPS", tenant=ec, environment=e2)
    assert (other.cluster, other.measured, other.others) == ("qa2usc", False, ("qa1s1/podppss1", "qa2usc/podpps"))
    assert "this one was not measured" in other.basis
    assert routing.measured_at("staging", "PODPPS", ec, "2026-12-02T03:00:00+00:00", environment=e2) is None
    assert routing.measured_at("staging", "PODPPS", ec, "2026-12-02T03:00:00+00:00", environment=e3)["run"] == "QA202612020252OWX2"


def test_route_check_says_split_not_seen_or_not_read_and_skips_busy_baselines():
    sent = {"dimension": {"requests": 600, "404": 300, "bytes": 0}}
    marker = {"requests": 300, "get": 300, "4xx": 150}
    split = routecheck.analyze(_burst(sent), {"qa1s1": RecordedProm({("podppss1", c): v for c, v in marker.items()}),
                                              "staging": RecordedProm({("podpps", c): v for c, v in marker.items()})}, busy=[])
    assert split["services"]["dimension"]["verdict"] == "split" and not split["conclusive"]
    nothing = routecheck.analyze(_burst(sent), {"qa1s1": RecordedProm({}), "staging": RecordedProm({})}, busy=[])
    assert nothing["services"]["dimension"]["verdict"] == "not seen"
    no_404 = routecheck.analyze(_burst(sent), {"qa1s1": RecordedProm({("pods1", "requests"): 600, ("pods1", "get"): 600}),
                                               "staging": RecordedProm({})}, busy=[])
    assert no_404["services"]["dimension"]["verdict"] == "unclear"  # the 404 marker did not show: not a clean match
    half = routecheck.analyze(_burst(sent), {"qa1s1": PromError("qa1s1: ConnectError"),
                                             "staging": RecordedProm({})}, busy=[])
    assert half["services"]["dimension"]["verdict"] == "not seen" and "qa1s1 not read" in half["services"]["dimension"]["text"]
    end, length = routecheck.window(_burst(sent)["burst"])
    busy = [(end - 2 * length, end - length)]  # another burst sat in the first baseline window
    skipped = routecheck.analyze(_burst(sent), {"qa1s1": RecordedProm({}), "staging": RecordedProm({})}, busy=busy)
    first_base = skipped["baseline_ends_utc"][0]
    assert first_base == routecheck._iso(end - 2 * length) and len(skipped["baseline_ends_utc"]) == 6


def test_route_check_tells_the_marker_from_someone_elses_traffic():
    # QA202612011745GNXL: the marker (GETs and their 404s) reached pods1 while podppss1 got +188 requests of another
    # caller (POSTs: its GETs and 4xx stayed flat). That is not a split.
    sent = {"evaluation": {"requests": 182, "404": 61, "bytes": 0}}
    prom = RecordedProm({("pods1", "requests"): 164, ("pods1", "get"): 164, ("pods1", "4xx"): 61,
                         ("podppss1", "requests"): 188})
    data = _burst(sent)
    data["analysis"] = a = routecheck.analyze(data, {"qa1s1": prom, "staging": RecordedProm({})}, busy=[])
    ev = a["services"]["evaluation"]
    assert ev["verdict"] == "serves" and (ev["cluster"], ev["namespace"]) == ("qa1s1", "pods1") and a["conclusive"]
    assert len(ev["other_traffic"]) == 1 and ev["other_traffic"][0].startswith("qa1s1 podppss1: requests +188")
    assert "other traffic, qa1s1 podppss1" in routecheck.format_analysis(data)


def test_a_re_analysis_that_reads_no_cluster_keeps_the_report(tmp_path, monkeypatch):
    """2026-12-02: re-analyzing three earlier bursts while both Prometheus answered 403 replaced their conclusive
    analyses with "no cluster could be read". A re-analysis that reads no cluster now keeps what the report holds."""
    from rtpe_qa import cli_more

    data = _burst({"dimension": {"requests": 600, "404": 300, "bytes": 0}})
    data["analysis"] = {"conclusive": True, "entrance": "qa1s1/pods1", "services": {}, "served": {}}
    path = tmp_path / "route-check.json"
    path.write_text(json.dumps({"testid": TAG, "result": "pass", "data": data}), encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    denied = {"qa1s1": PromError("qa1s1: Prometheus query answered HTTP 403."),
              "staging": PromError("staging: Prometheus query answered HTTP 403.")}
    monkeypatch.setattr(cli_more, "_route_check_proms", lambda http, env: denied)
    assert cli_more._route_check_finish(data, path, {}, True, sleep=lambda s: None) == 1
    assert path.read_text(encoding="utf-8") == before and data["analysis"]["conclusive"]

def test_a_security_probe_kind_has_its_own_marker_of_refused_requests():
    """Coordinator 2026-12-02: the per-operation probes carry no valid token of a tenant, so the tenant's routing does not
    say where they land: each probe kind (S1-S4) gets a marker of refused requests (401/403), counted on both clusters."""
    client = _ec_client()
    p = routecheck.plan(client, services=None, rate=None, duration=None, dataset=routecheck.OWN, auth="none")
    assert set(p.services) == {"conversion", "dimension", "evaluation", "lookup"} and set(p.skipped) == {"uom", "prontoui"}
    (e,) = p.markers["dimension"]
    assert e.key == "dimension.getDimensionMetadata_1#none" and e.marker_404 and e.variants[0].probe
    assert e.accepts(401) and e.accepts(403) and not e.accepts(404) and TAG in e.variants[0].url
    assert e.to_k6()["variants"][0]["noauth"] is True and e.call_auth() is None
    unsigned = routecheck.plan(client, services=["lookup"], rate=None, duration=None, dataset=routecheck.OWN, auth="unsigned")
    v = unsigned.markers["lookup"][0].to_k6()["variants"][0]
    assert v["headers"]["Authorization"].startswith("Bearer ") and v["headers"]["Authorization"].endswith(".")  # alg none
    other = routecheck.plan(client, services=["conversion"], rate=None, duration=None, dataset=routecheck.OWN, auth="other-service")
    m = other.markers["conversion"][0]
    assert m.to_k6()["variants"][0]["token_service"] == m.token_service != "conversion" and "token" not in json.dumps(m.to_k6()).lower().replace("token_service", "")
    assert not p.own  # no list is read for a probe marker
    with pytest.raises(GuardError, match="one of none"):
        routecheck.plan(client, services=None, rate=None, duration=None, dataset=routecheck.OWN, auth="forged")

def test_where_a_security_probe_kind_lands_is_recorded_apart_from_the_tenants_routing(tmp_path):
    """2026-12-02 (RTPE-EC-2, qa2 PODPPS): no-token (S1) and malformed-token (S2) probes land on qa2usc podpps; lookup's
    refusals moved only its 4xx channel (its GETs within the noise): noted, not counted."""
    serves = lambda c, n, share: {"verdict": "serves", "cluster": c, "namespace": n, "text": f"served by {c} {n} ({share})"}  # noqa: E731
    a = {"services": {"conversion": serves("qa2usc", "podpps", 0.99), "dimension": serves("qa2usc", "podpps", 0.91),
                      "lookup": {"verdict": "unclear", "text": "counters moved, but not the marker's own channels (GETs and 4xx)",
                                 "candidates": [{"cluster": "qa2usc", "namespace": "podpps",
                                                 "4xx": {"verdict": "moved", "delta": 96.0, "expected": 121}}]}},
         "served": {"conversion": "qa2usc/podpps", "dimension": "qa2usc/podpps"}, "entrance": None, "conclusive": False}
    data = {"testid": "QA202612021348ABCD", "origin": "local", "entrance": "staging/PODPPS", "auth": "none", "account": "rtpe-ec2",
            "burst": {"start_utc": "2026-12-02T13:48:20+00:00", "end_utc": "2026-12-02T13:50:23+00:00",
                      "sent": {"conversion": {"requests": 601}, "dimension": {"requests": 600}, "lookup": {"requests": 121}}},
            "analysis": a}
    path = tmp_path / "serving.yaml"
    assert routecheck.record_result(data, path) == path
    stored = yaml.safe_load(path.read_text(encoding="utf-8"))["origins"]["local"]["entrances"]["staging/PODPPS"]
    probe = stored["probes"]["none"]
    assert (probe["cluster"], probe["namespace"], probe["run"]) == ("qa2usc", "podpps", "QA202612021348ABCD")
    assert "lookup: counters moved" in probe["how"] and "4xx +96 of 121 on qa2usc podpps" in probe["how"]
    assert stored["tenants"] == {}  # the tenants' routing is untouched
    split = {**a, "services": {**a["services"], "lookup": serves("qa1s1", "podppss1", 1.0)}}
    assert routecheck.record_result({**data, "analysis": split}, tmp_path / "other.yaml") is None  # disagreeing places: not recorded
