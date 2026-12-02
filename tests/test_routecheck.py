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

    burst = routecheck.send(p, client, run_dir=tmp_path / TAG, env={}, runner=k6)
    assert len(seen) == 3  # the verification pass: every marker once
    assert burst["sent"]["dimension"] == {"requests": 602, "404": 301, "bytes": burst["sent"]["dimension"]["bytes"]}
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
