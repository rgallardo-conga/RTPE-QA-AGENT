"""Endpoint x test-type matrix (rtpe_qa.coverage) and component manifests (rtpe_qa.manifests)."""

import json

import pytest

from rtpe_qa import catalog, coverage, manifests, openapi


def test_executor_registry():
    ids = {a.id for a in coverage.assets()}
    assert {"health", "eval-smoke", "probe-lookup", "sweep", "security", "recipe:e2e-mini", "load:evaluation-dataset1",
            "k6:smoke", "k6:health", "legacy:RTPE/create-rtpe-data.js", "pw:verify", "pw:gateway"} <= ids
    health = coverage.asset("health")
    assert len(health.ops) == 22 and health.ops == coverage.asset("k6:health").ops  # the agent mirrors the k6 health check
    assert coverage.asset("legacy:uom/load-uoms.js").blocked
    with pytest.raises(KeyError):
        coverage.asset("nope")


def test_matrix_shape_and_gaps():
    m = coverage.build_matrix()
    assert len(m["operations"]) == len(openapi.load_operations()) == 519
    assert m["columns"][-1] == "ui" and len(m["columns"]) == 9
    ui = {svc: row["columns"]["ui"]["covered"] for svc, row in m["summary"].items()}
    assert ui["prontoui"] == 4 and sum(ui.values()) == 4  # the Lookup page suite (rtpe_qa.ui) and its BFF reads
    assert m["operations"]["prontoui.getMenus"]["cells"]["ui"] == ["ui:lookup-page"]
    get_values = m["operations"]["evaluation.getValues"]
    assert {"smoke", "functional", "load", "performance", "soak/spike/stress"} <= set(get_values["cells"])
    assert "evaluate_price_items" in get_values["components"]
    assert "sweep" in m["operations"]["lookup.getTableMetadataByName"]["cells"]["contract"]
    total = sum(r["total"] for r in m["summary"].values())
    assert total == 519 and sum(r["any"] for r in m["summary"].values()) <= total
    one = coverage.build_matrix("uom")
    assert list(one["summary"]) == ["uom"] and len(one["operations"]) == 60


def test_published_matrix_is_generated_from_code():
    """docs/test-matrix.md and .json must be the generator's output (rtpe-qa matrix --write), never hand edits."""
    m = coverage.build_matrix()
    docs = catalog.root() / "docs"
    assert (docs / "test-matrix.md").read_text(encoding="utf-8") == coverage.matrix_markdown(m), "run: rtpe-qa matrix --write"
    assert json.loads((docs / "test-matrix.json").read_text(encoding="utf-8")) == json.loads(coverage.matrix_json(m))


def _report(testid, kind, when, data, live=True):
    return {"testid": testid, "kind": kind, "when_utc": when, "live": live, "data": data,
            "where": {"realm": "staging"}, "who": {"service_account": "control-developers"}}


def test_verified_live_extracts_every_report_kind_and_the_latest_run_wins(tmp_path):
    from rtpe_qa import verified

    sweep_row = {"op": {"service": "lookup", "operation_id": "getTableMetadataByName"}, "verdict": "pass"}
    probes = [{"check": c, "service": "uom.GetUom", "verdict": v, "detail": ""} for c, v in (("S1", "pass"), ("S2", "warn"))]
    health = [{"request": {"service": "lookup", "method": "GET", "url": "https://lookup-pps.x/api/table"}, "ok": False,
               "known_issue": "lookup-list-500-control-developers"}]
    smoke = [{"url": "https://evaluation-pps.x/api/method/name/PM1/values/batch", "status": 200, "items": 10, "correct": 10}]
    steps = [{"call": "dimension.createDimension", "ok": True}, {"call": "dimension.deleteDimension_1", "ok": False}]
    assert verified.extract(_report("A", "sweep", "1", [sweep_row])) == {"lookup.getTableMetadataByName": {"sweep": "pass"}}
    assert verified.extract(_report("A", "security-operations", "1", probes)) == {"uom.GetUom": {"security-operations": "warn"}}
    assert verified.extract(_report("A", "health", "1", health)) == {"lookup.getAllIdAndNames": {"health": "known"}}
    assert verified.extract(_report("A", "eval-smoke", "1", smoke)) == {"evaluation.getValues": {"eval-smoke": "pass"}}
    assert verified.extract(_report("A", "recipe-x", "1", steps))["dimension.deleteDimension_1"] == {"recipe:x": "fail"}
    gap = [{"call": "conversion.upsertCategory", "ok": False}]  # 403 CONV-000403: the account lacks the unit privilege
    gap_run = {**_report("A", "recipe-lifecycle-conversion-units", "1", gap), "who": {"service_account": "rtpe-ec2"}}
    assert verified.extract(gap_run) == {}  # an account gap of the lifecycle is no result for its endpoints
    assert verified.extract({**gap_run, "who": {"service_account": "company-p"}}) == {
        "conversion.upsertCategory": {"recipe:lifecycle-conversion-units": "fail"}}
    assert verified.extract(_report("A", "sweep", "1", [sweep_row], live=False)) == {}  # dry runs verify nothing

    # a run whose report now yields nothing (an account gap declared later) loses its earlier entries; others keep theirs
    pass_run = {**_report("QA0", "recipe-lifecycle-conversion-units", "2026-11-28T06:00", [{"call": "conversion.upsertCategory", "ok": True}]),
                "who": {"service_account": "company-p"}}
    gap_rec = verified.merge({}, [pass_run, {**gap_run, "testid": "QAG", "when_utc": "2026-12-02T15:44"}])
    assert gap_rec["operations"]["conversion.upsertCategory"]["recipe:lifecycle-conversion-units"]["run"] == "QA0"
    stale = {"runs": {"QAG": {"kind": "recipe-lifecycle-conversion-units", "when_utc": "2026-12-02T15:44", "realm": "staging"},
                      **gap_rec["runs"]},
             "operations": {"conversion.upsertCategory": {"recipe:lifecycle-conversion-units": {"verdict": "fail", "run": "QAG"}}}}
    redone = verified.merge(stale, [pass_run], silent={"QAG"})
    assert redone["operations"]["conversion.upsertCategory"]["recipe:lifecycle-conversion-units"] == {"verdict": "pass", "run": "QA0"}
    assert all(v["run"] != "QAG" for per in redone["clusters"].values() for e in per.values() for v in e.values())

    failed = {**sweep_row, "verdict": "server"}
    newer = verified.merge({}, [_report("QA2", "sweep", "2026-11-27T23:00", [sweep_row]),
                                _report("QA1", "sweep", "2026-11-27T22:00", [failed])])
    assert newer["operations"]["lookup.getTableMetadataByName"]["sweep"] == {"verdict": "pass", "run": "QA2"}
    assert list(newer["runs"]) == ["QA2"]  # runs no operation points to are dropped
    again = verified.merge(newer, [_report("QA3", "sweep", "2026-11-28T09:00", [failed])])
    assert again["operations"]["lookup.getTableMetadataByName"]["sweep"]["verdict"] == "fail"
    path = tmp_path / "verified-live.yaml"
    path.write_text(verified.dump(again), encoding="utf-8")
    assert verified.load(path) == again


def test_matrix_separates_planned_from_verified_live():
    m = coverage.build_matrix()
    for row in m["summary"].values():
        assert row["verified_any"] <= row["any"]
        assert all(v["verified"] <= v["covered"] + v["blocked_only"] for v in row["columns"].values())
        per_cluster = [s["verified"] for s in row["serving"].values()]  # an operation verified through two clusters counts in each
        # per cluster: its latest result there (an operation can pass on one cluster and fail on the other)
        assert all(n <= row["eligible"] for n in per_cluster) and sum(per_cluster) >= row["verified_any"]
    text = coverage.matrix_markdown(m)
    assert "## Verified live" in text and "verified / planned" in text
    assert "### Verified live per serving cluster" in text


def test_verified_live_records_which_cluster_served_each_run(monkeypatch):
    from rtpe_qa import routing, verified

    row = lambda op: [{"op": {"service": op.split(".")[0], "operation_id": op.split(".")[1]}, "verdict": "pass"}]  # noqa: E731
    measured = {**_report("QA202612011800AAAA", "sweep", "2026-12-01T18:00", row("lookup.getTableMetadataByName")),
                "where": {"realm": "qa1s1", "namespace": "POD"},
                "serving": {"origin": "local", "entrance": "qa1s1/POD", "cluster": "qa1s1", "namespace": "pods1",
                            "basis": "measured 2026-12-01, QA202612011745GNXL", "measured": True, "run": "QA202612011745GNXL"}}
    older = {**_report("QA202611281000BBBB", "sweep", "2026-11-28T10:00", row("dimension.getDimensionMetadata_1")),
             "where": {"realm": "staging", "namespace": "PODPPS"}}
    first = {"staging/PODPPS": {"cluster": "qa1s1", "namespace": "podppss1", "verified_utc": "2026-12-01T17:33:04+00:00",
                                "run": "QA2026120117306UCX"}}
    monkeypatch.setattr(routing, "_entrances", lambda o: first if o == "local" else {})
    rec = verified.merge({}, [measured, older])
    new, old = rec["runs"]["QA202612011800AAAA"], rec["runs"]["QA202611281000BBBB"]
    assert (new["served_by"], new["serving_basis"], new["namespace"]) == \
        ("qa1s1/pods1", "measured (route-check QA202612011745GNXL)", "POD")  # its report's own route-check
    # coordinator 2026-12-02: measured wherever a route-check of the run's tenant and entrance exists (here: after the run)
    assert (old["served_by"], old["serving_basis"]) == ("qa1s1/podppss1", "measured (route-check QA2026120117306UCX)")
    later = {**_report("QA202612021100DDDD", "sweep", "2026-12-02T11:00", row("dimension.listDimensions")),
             "where": {"realm": "staging", "namespace": "PODPPS"}}
    monkeypatch.setattr(routing, "_entrances", lambda o: {"staging/PODPPS": {
        "cluster": "qa2usc", "namespace": "podpps", "run": "QA202612021000CCCC", "verified_utc": "2026-12-02T10:00:00+00:00",
        "history": [{"cluster": "qa1s1", "namespace": "podppss1", "run": "QA2026120117306UCX",
                     "verified_utc": "2026-12-01T17:33:04+00:00"}]}})
    both = verified.merge(rec, [older, later])["runs"]
    assert both["QA202611281000BBBB"]["serving_basis"] == "measured (route-check QA2026120117306UCX)"  # in force at its time
    assert (both["QA202612021100DDDD"]["served_by"], both["QA202612021100DDDD"]["serving_basis"]) == \
        ("qa2usc/podpps", "measured (route-check QA202612021000CCCC)")
    monkeypatch.setattr(routing, "_entrances", lambda o: {})
    fresh = verified.merge({}, [older])["runs"]["QA202611281000BBBB"]
    assert (fresh["served_by"], fresh["serving_basis"]) == ("qa2usc/podpps", "nominal")  # nothing measured: the realm's own
    summary = {"lookup": {"eligible": 3, "serving": {"qa1s1": {"verified": 2, "measured": 1}}}}
    text = "\n".join(coverage._serving_section(summary, rec["runs"]))
    assert "| service | eligible | qa1s1 | qa2usc |" in text and "| lookup | 3 | 2 (1 measured) | 0 |" in text
    # per serving cluster: a later run on another cluster never replaces this cluster's result
    first = {**_report("QA202612011800FFFF", "sweep", "2026-12-01T18:00", row("lookup.getTableMetadataByName")),
             "where": {"realm": "staging", "namespace": "PODPPS"}, "who": {"service_account": "control-developers"}}
    second = {**_report("QA202612021400GGGG", "sweep", "2026-12-02T14:00",
                        [{"op": {"service": "lookup", "operation_id": "getTableMetadataByName"}, "verdict": "server"}]),
              "where": {"realm": "staging", "namespace": "PODPPS"}, "who": {"service_account": "rtpe-ec"}}
    ec = "d4b397ad-4a63-4dc7-83f3-af27853ffa53"
    monkeypatch.setattr(routing, "_entrances", lambda o: {"staging/PODPPS": {"tenants": {
        routing.default_tenant(): {"cluster": "qa1s1", "namespace": "podppss1", "run": "QA2026120202579SRR",
                                   "verified_utc": "2026-12-02T02:59:10+00:00"},
        ec: {"cluster": "qa2usc", "namespace": "podpps", "run": "QA202612020252OWX2", "verified_utc": "2026-12-02T02:54:50+00:00"}}}}
        if o == "local" else {})
    both = verified.merge({}, [first, second])
    assert both["operations"]["lookup.getTableMetadataByName"]["sweep"] == {"verdict": "fail", "run": "QA202612021400GGGG"}
    assert both["clusters"]["qa1s1"]["lookup.getTableMetadataByName"]["sweep"] == {"verdict": "pass", "run": "QA202612011800FFFF"}
    assert both["clusters"]["qa2usc"]["lookup.getTableMetadataByName"]["sweep"]["verdict"] == "fail"
    assert set(both["runs"]) == {"QA202612011800FFFF", "QA202612021400GGGG"}  # both kept: each is a cluster's latest
    kept = verified.merge(both, [second])  # the first run's folder is gone: its cluster entry is carried over
    assert kept["clusters"]["qa1s1"]["lookup.getTableMetadataByName"]["sweep"]["run"] == "QA202612011800FFFF"


def test_a_run_is_measured_only_for_the_services_its_route_check_sent(monkeypatch):
    """2026-12-02: the RTPE-EC route-checks sent conversion, dimension, evaluation and lookup only: an RTPE-EC run's uom
    and prontoui operations count as verified on qa2usc but not as measured there."""
    from rtpe_qa import routing, verified

    ec = "d4b397ad-4a63-4dc7-83f3-af27853ffa53"
    four = {s: "qa2usc/podpps" for s in ("conversion", "dimension", "evaluation", "lookup")}
    monkeypatch.setattr(routing, "_entrances", lambda o: {"staging/PODPPS": {"tenants": {ec: {
        "cluster": "qa2usc", "namespace": "podpps", "run": "QA202612020252OWX2", "services": four}}}} if o == "local" else {})
    runs = {"EC": {"realm": "staging", "namespace": "PODPPS", "account": "rtpe-ec2", "origin": "local",
                   "serving_basis": "measured (route-check QA202612020252OWX2)", "serving_unmeasured": ["prontoui", "uom"]},
            "CMP": {"realm": "staging", "account": "rtpe-ec", "serving_basis": "measured (server-side comparison)"},
            "NOM": {"realm": "staging", "account": "company-p", "serving_basis": "nominal"}}
    measured = coverage._measured_for(runs)
    assert measured("EC", "lookup") and not measured("EC", "uom") and not measured("EC", "prontoui")
    assert measured("CMP", "lookup") and not measured("NOM", "lookup")
    ec_run = {**_report("QA202612021200EEEE", "sweep", "2026-12-02T12:00", [{"op": {"service": "uom", "operation_id":
              "GetUom"}, "verdict": "pass"}]), "who": {"service_account": "rtpe-ec2"}, "where": {"realm": "staging",
                                                                                         "namespace": "PODPPS"}}
    rec = verified.merge({}, [ec_run])["runs"]["QA202612021200EEEE"]  # recorded: which services its route-check skipped
    assert (rec["serving_basis"], rec["serving_unmeasured"]) == ("measured (route-check QA202612020252OWX2)", ["prontoui", "uom"])


def test_a_measurement_holds_for_its_tenant_and_a_comparison_says_where_a_run_landed(monkeypatch, tmp_path):
    """2026-12-02: through the same qa2 PODPPS hosts, from the same computer, Control Developers' requests land on qa1s1
    (route-check) while RTPE-EC's landed on qa2usc (QA202612020143DZMO: qa2usc lookup +0.21 req/s for 0.28 sent, qa1s1
    +0.00). A measurement applies only to its tenant; budgets for an unmeasured tenant take the stricter cluster."""
    from rtpe_qa import capacity, report as report_mod, routing, verified

    cd, ec = routing.default_tenant(), "d4b397ad-4a63-4dc7-83f3-af27853ffa53"
    first = {"staging/PODPPS": {"cluster": "qa1s1", "namespace": "podppss1", "verified_utc": "2026-12-01T17:33:04+00:00",
                                "run": "QA2026120117306UCX"}}  # written before measurements were per tenant: the default's
    monkeypatch.setattr(routing, "_entrances", lambda o: first if o == "local" else {})
    monkeypatch.delenv("TF_BUILD", raising=False)
    monkeypatch.delenv("RTPE_QA_ORIGIN", raising=False)
    assert routing.serving("staging", "PODPPS", tenant=cd).cluster == "qa1s1" and routing.measurement_tenant("QA2026120117306UCX") == cd
    other = routing.serving("staging", "PODPPS", tenant=ec)
    assert (other.cluster, other.namespace, other.measured, other.others) == ("qa2usc", "podpps", False, ("qa1s1/podppss1",))
    assert "not measured for RTPE-EC" in other.basis
    strict = capacity.budget("staging", "evaluation", "PODPPS", tenant=ec)  # qa2usc 29 / 106.3, qa1s1 23 / 231.5
    assert (strict.start_rps, strict.ceiling_rps) == (23.0, 106.3) and strict.stricter_of
    assert capacity.budget("staging", "evaluation", "PODPPS", tenant=cd).ceiling_rps == 231.5
    run = tmp_path / "QA202612020143DZMO"
    run.mkdir()
    (run / "compare-server.json").write_text(json.dumps({"entries": [
        {"prometheus": "qa1s1", "namespace": "podppss1", "verdict": "mismatch (server-side added -0.00 rps vs client 0.28 rps)"},
        {"prometheus": "staging", "namespace": "podpps", "verdict": "match"}]}), encoding="utf-8")
    monkeypatch.setattr(report_mod, "runs_dir", lambda: tmp_path)
    measured_for_cd = {"origin": "local", "entrance": "staging/PODPPS", "cluster": "qa1s1", "namespace": "podppss1",
                       "basis": "measured 2026-12-01, QA2026120117306UCX", "measured": True, "run": "QA2026120117306UCX"}
    ec_run = {**_report("QA202612020143DZMO", "sweep", "2026-12-02T01:48", [{"op": {"service": "lookup", "operation_id":
              "getAllIdAndNames"}, "verdict": "pass"}]), "who": {"service_account": "rtpe-ec", "tenant": ec},
              "where": {"realm": "staging", "namespace": "PODPPS"}, "serving": measured_for_cd}
    runs = verified.merge({}, [ec_run])["runs"]["QA202612020143DZMO"]
    assert (runs["served_by"], runs["serving_basis"]) == ("qa2usc/podpps", "measured (server-side comparison)")
    (run / "compare-server.json").unlink()  # without the comparison: the report's measurement was another tenant's
    runs = verified.merge({}, [ec_run])["runs"]["QA202612020143DZMO"]
    assert (runs["served_by"], runs["serving_basis"]) == ("qa2usc/podpps", "nominal")
    stale = {"QA202612020143DZMO": {"served_by": "qa1s1/podppss1", "serving_basis": "inferred (QA2026120117306UCX)",
                                    "realm": "staging", "account": "rtpe-ec"}}  # inferred before measurements were per tenant
    assert verified.merge({"runs": stale}, [ec_run])["runs"]["QA202612020143DZMO"]["served_by"] == "qa2usc/podpps"


def test_matrix_shows_where_executors_run_companyp_and_the_account_gap():
    text = coverage.matrix_markdown(coverage.build_matrix())
    companyp = "bdd00000-0000-0000-0000-bdd000000000"
    assert f"| company-p | CompanyP | {companyp} | staging: {companyp}; qa1s1: {companyp} |" in text
    assert "| control-developers |" in text and "(default)" in text and "EC pool" in text
    assert "functional / dataset1 or companyp-default" in text and "smoke / companyp-default" in text
    assert "account gap: control-developers, rtpe-ec, rtpe-ec2, rtpe-ec3 answer 403 CONV-000403" in text


def test_component_manifests_are_valid():
    assert manifests.validate() == []
    comps = manifests.load_all()
    services = {c.service for c in comps.values()}
    assert {"conversion", "dimension", "evaluation", "lookup", "prontoui", "uom", "all"} <= services
    assert comps["create_dimension"].cleanup == "delete_dimension" and comps["delete_dimension"].destructive
    assert "recipe:lifecycle-dimension-structure" in manifests.executor_assets(comps["create_dimension"])


def test_broken_manifests_are_reported(tmp_path, monkeypatch):
    (tmp_path / "bad_writer.yaml").write_text(
        "name: bad_writer\nservice: lookup\ndescription: x\noperations: [lookup.createTableMetadata]\ninputs: []\noutputs: []\n"
        "requires: [nothing_like_this]\nproduces: [table]\ndestructive: false\nprod_safe: true\ncleanup: null\n"
        "executor: {k6_legacy: RTPE/nope.js, recipe: 'lifecycle-conversion-currency-codes#upsertCurrencyCode', playwright: tests/api/e2e/none.spec.ts,\n"
        "           k6_modern: smoke-cleanup}\n",
        encoding="utf-8")
    (tmp_path / "unknown_op.yaml").write_text(
        "name: unknown_op\nservice: lookup\ndescription: x\noperations: [lookup.nope]\ninputs: []\noutputs: []\nrequires: []\n"
        "produces: []\ndestructive: false\nprod_safe: true\ncleanup: null\nexecutor: {call: lookup.nope}\n", encoding="utf-8")
    monkeypatch.setattr(manifests, "folder", lambda: tmp_path)
    manifests.load_all.cache_clear()
    try:
        problems = "\n".join(manifests.validate())
    finally:
        manifests.load_all.cache_clear()
    assert "requires 'nothing_like_this'" in problems
    assert "prod_safe needs read-only operations" in problems
    assert "needs a cleanup component" in problems
    assert "RTPE/nope.js does not resolve" in problems and "none.spec.ts does not resolve" in problems
    assert "lifecycle-conversion-currency-codes#upsertCurrencyCode sends none of the component's operations" in problems
    assert "upsertCurrencyCode cannot run" not in problems  # runnable with rtpe-ec since the user decision of 2026-11-30
    assert "k6_modern: smoke-cleanup cannot run (deletes the smoke data of an earlier run" in problems
    assert "unknown_op.yaml: operations must be non-empty keys of specs/" in problems

def test_a_security_probe_run_counts_where_each_probe_kind_landed(monkeypatch):
    """2026-12-02: no-token and malformed-token probes through the qa2 PODPPS hosts land on qa2usc for every tenant; the
    probe kinds that carry the account (unsigned JWT, another service's token) land where they were measured for its
    tenant, else (not measured) on the run's own serving cluster, unmeasured."""
    from rtpe_qa import routing, verified

    cd = routing.default_tenant()
    four = {s: "x" for s in ("conversion", "dimension", "evaluation", "lookup")}
    probes = {"none": {"cluster": "qa2usc", "namespace": "podpps", "run": "QA202612021348ABCD", "services": four},
              "malformed": {"cluster": "qa2usc", "namespace": "podpps", "run": "QA202612021352ABCD", "services": four},
              "other-service": {"tenants": {cd: {"cluster": "qa1s1", "namespace": "podppss1", "run": "QA202612021520ABCD",
                                                 "services": four}}}}
    monkeypatch.setattr(routing, "_entrances", lambda o: {"staging/PODPPS": {"tenants": {cd: {
        "cluster": "qa1s1", "namespace": "podppss1", "run": "QA2026120202579SRR", "verified_utc": "2026-12-02T02:59:10+00:00"}},
        "probes": probes}} if o == "local" else {})
    findings = [{"check": c, "service": "lookup.getTableMetadataByName", "verdict": v}
                for c, v in (("S1 no token", "pass"), ("S2 malformed token", "pass"), ("S3 unsigned JWT", "fail"),
                             ("S4 token of another service", "pass"))]
    rep = {**_report("QA202611301431ZZZZ", "security-operations", "2026-11-30T14:31", findings),
           "who": {"service_account": "control-developers", "tenant": cd}, "where": {"realm": "staging", "namespace": "PODPPS"}}
    rec = verified.merge({}, [rep])
    run = rec["runs"]["QA202611301431ZZZZ"]
    assert run["served_by"] == "qa1s1/podppss1" and run["served_by_probes"] == {
        "malformed": "qa2usc/podpps", "none": "qa2usc/podpps", "other-service": "qa1s1/podppss1"}
    by = rec["clusters"]
    assert by["qa2usc"]["lookup.getTableMetadataByName"]["security-operations"]["verdict"] == "pass"  # S1, S2
    assert by["qa1s1"]["lookup.getTableMetadataByName"]["security-operations"]["verdict"] == "fail"   # S3 (not measured), S4
    measured = coverage._measured_for(rec["runs"])
    assert measured("QA202611301431ZZZZ", "lookup", "qa2usc") and measured("QA202611301431ZZZZ", "lookup", "qa1s1")
    assert not measured("QA202611301431ZZZZ", "uom", "qa2usc")  # uom: no probe kind measured on its own host
