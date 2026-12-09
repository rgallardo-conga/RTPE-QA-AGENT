"""Legacy k6 scripts as executors (rtpe_qa.legacy) and the run-tag/cleanup semantics of the k6 suite and
Playwright runners. No network: k6/npx are never started (subprocess is replaced)."""

import fnmatch
import re
from pathlib import Path

import pytest

from rtpe_qa import catalog, executors, inventory, jsscan, legacy, openapi, report
from rtpe_qa.protected import RUN_TAG_RE, ProtectedDataError
from rtpe_qa.target import SUITES, GuardError, resolve_target

TAG = "QA202611271200ABCD"


def _rel(step) -> str:
    """Script of a legacy k6 step, relative to tools/k6 (the command carries its absolute path)."""
    return Path(step.command[-1]).relative_to(legacy.root()).as_posix()


def ec(realm="qa2"):
    return resolve_target(realm, suite="heavy", service_account="rtpe-ec2", env={})


# ----------------------------------------------------------------------------- catalog consistency


def test_every_legacy_entry_is_cataloged_and_valid():
    scripts = legacy.scripts()
    assert set(scripts) == set(inventory.entries("k6_legacy")), "catalog/legacy-k6.yaml and suite-routes.yaml disagree"
    types = set(catalog.load("test-types")["types"])
    for name, s in scripts.items():
        assert set(s.types) <= types, name
        assert s.data in ("read", "own", "delete_by_code", "modifies", "bulk"), name
        assert s.suite is None or s.suite in SUITES, name
        if s.blocked:
            continue
        assert s.credential == "key" or re.fullmatch(r"token:\w+", s.credential or ""), name
        assert s.dataset in ("none", "own", *legacy.CATALOGED), name
        if s.cleanup:
            assert scripts[s.cleanup].role == "cleanup" and not scripts[s.cleanup].blocked, name
        if s.code == "reads":
            assert s.dataset == "own" or s.role == "cleanup", name
    for flow, steps in legacy.flows().items():
        assert all(step in scripts and not scripts[step].blocked for step in steps), flow
    assert not set(legacy.flows()) & set(legacy.blocked_flows())


def test_catalog_agrees_with_what_the_scripts_do():
    """Writers are never classified read-only; tenant-wide operations need an EC account; destructive_scripts holds."""
    scripts = legacy.scripts()
    for name, s in scripts.items():
        kinds = set()
        for key in s.ops:
            service, _, op_id = key.partition(".")
            op = openapi.find(service, op_id)
            kinds.add(openapi.classify(op))
            if (openapi.is_forbidden(op) or openapi.is_disruptive(op)) and not s.blocked:
                assert s.suite == "heavy", f"{name} sends {key}"
        if kinds & {"write", "delete"}:
            assert s.data != "read", name
        if not s.blocked and s.writes:
            assert s.code in ("sets", "reads"), name
        cls = legacy.destructive_class(name)
        if cls == "bulk_never":
            assert s.blocked, name
        if cls == "by_code_only" and not s.blocked:
            assert s.code == "reads" and s.role == "cleanup", name
        if cls == "modifies_existing_data":
            assert s.blocked or s.code in ("sets", "reads"), name
    assert legacy.destructive_class("conversion/bridge-currency-conversions/delete-all-currencies.js") == "bulk_never"


# ----------------------------------------------------------------------------- plans


def test_flow_plan_uses_one_run_tag_and_always_cleans_up():
    plan = legacy.plan(ec(), ["rtpe-e2e"], extra={"RATE": "5"})
    assert RUN_TAG_RE.fullmatch(plan.run_tag) and not plan.reused_tag
    assert [_rel(s) for s in plan.steps][:3] == ["RTPE-E2E/create-currency-data.js", "RTPE-E2E/create-dimension-data.js",
                                                 "RTPE-E2E/create-lookup-data.js"]
    assert [_rel(s) for s in plan.cleanups] == ["RTPE-E2E/delete-rtpe-data.js"]
    for step in plan.steps + plan.cleanups:
        assert step.env["CODE"] == plan.run_tag and step.env["REALM"] == "staging" and step.env["CLOUD"] == "proscloud"
        assert "PRIVATE_KEY" not in step.env and "PRIVATE_KEY" in step.secret_env  # the key path only via the child env
    assert all(s.env.get("RATE") == "5" for s in plan.steps) and "RATE" not in plan.cleanups[0].env
    assert "deletes only objects named with CODE" in plan.describe()


def test_creators_get_their_cleanups_and_blocked_flows_are_refused():
    plan = legacy.plan(ec(), ["rtpe-load"])
    assert [_rel(s) for s in plan.cleanups] == ["RTPE/delete-rtpe-data.js"]
    for flow in ("rtpe-data-operations", "rtpe-guidance-method"):
        with pytest.raises(GuardError, match="blocked"):
            legacy.plan(ec(), [flow])


@pytest.mark.parametrize("items, extra, match", [
    (["RTPE/delete-rtpe-data.js"], {}, "only as the cleanup"),
    (["RTPE-E2E/delete-rtpe-data.js"], {}, "only as the cleanup"),
    (["RTPE/evaluate-price-items.js"], {}, "after its creator"),
    (["RTPE/create-rtpe-data.js"], {"PRICING_METHOD": "PM1"}, "tuning knobs"),
    (["RTPE/create-rtpe-data.js"], {"CODE": "X"}, "set by the agent"),
    (["RTPE/create-rtpe-data.js"], {"PRIVATE_KEY": "x"}, "set by the agent"),
    (["RTPE/create-evaluation-data.js"], {}, "blocked"),
    (["RTPE/delete-evaluation-data.js"], {}, "blocked"),
    (["evaluation/event-based-cache-eviction/update-lookup-items.js"], {}, "blocked"),
    (["uom/load-uoms.js"], {}, "blocked"),
    (["nope.js"], {}, "not a cataloged"),
])
def test_refusals(items, extra, match):
    with pytest.raises(GuardError, match=match):
        legacy.plan(ec(), items, extra=extra)


def test_an_earlier_run_tag_only_reads_and_never_bulk():
    """User decision 2026-11-27: objects of earlier runs are existing data. A tag passed in reaches readers only."""
    for items in (["RTPE/delete-rtpe-data.js"], ["rtpe-e2e"], ["RTPE/create-rtpe-data.js"]):
        with pytest.raises(GuardError, match="never takes --run-tag"):
            legacy.plan(ec(), items, run_tag=TAG)
    plan = legacy.plan(ec(), ["RTPE/evaluate-price-items.js"], run_tag=TAG)
    assert plan.reused_tag and plan.steps[0].env["CODE"] == TAG and not plan.cleanups
    with pytest.raises(GuardError, match="Invalid run tag"):
        legacy.plan(ec(), ["RTPE/evaluate-price-items.js"], run_tag="PPPPPP")
    script = legacy.scripts()["conversion/bridge-currency-conversions/delete-all-currencies.js"]
    with pytest.raises(GuardError, match="blocked"):
        legacy.check_script(script, ec())
    unblocked = legacy.Script(**{**script.__dict__, "blocked": None})
    with pytest.raises(ProtectedDataError, match="bulk_never"):
        legacy.check_script(unblocked, ec())


def test_runnable_writers_name_their_objects_from_code():
    """From the scan (catalog/suite-routes.yaml name_env): a writer or cleanup runs only when CODE names its objects."""
    scripts = legacy.scripts()
    for name, s in scripts.items():
        if s.writes and not s.blocked:
            assert legacy.name_problem(s) is None, name
    for name in ("RTPE/create-evaluation-data.js", "RTPE/delete-evaluation-data.js", "RTPE/delete-conversion-data.js",
                 "RTPE/create-lookup-data.js", "RTPE/delete-pm-guidance.js"):
        assert scripts[name].blocked and scripts[name].facts["name_env"]["NAME"] == "literal", name
        forced = legacy.Script(**{**scripts[name].__dict__, "blocked": None, "data": "own", "code": "reads"})
        with pytest.raises(ProtectedDataError, match="fixed default"):
            legacy.check_script(forced, ec())
    assert scripts["RTPE-E2E/delete-rtpe-data.js"].facts["name_env"]["DIM_NAME"] == "code"
    assert jsscan.name_default_kind("'PM1'") == "literal" and jsscan.name_default_kind(" `DIM-${CODE}-`") == "code"
    assert jsscan.name_default_kind(None) == "none"


def test_target_guards_for_legacy_scripts():
    perf_qa1 = resolve_target("qa1", suite="performance", dataset="dataset1", env={})
    with pytest.raises(GuardError, match="EC account"):
        legacy.plan(perf_qa1, ["rtpe-load"])
    with pytest.raises(GuardError, match="hard-codes the hosts of staging"):
        legacy.plan(resolve_target("qa1", suite="performance", dataset="dataset2", env={}), ["evaluation/rtpe-300-QA.js"])
    with pytest.raises(GuardError, match="--namespace POD"):
        legacy.plan(resolve_target("qa2", suite="performance", dataset="dataset2", env={}), ["evaluation/rtpe-300-QA.js"])
    with pytest.raises(GuardError, match="company-p"):
        legacy.plan(resolve_target("qa2", suite="performance", env={}), ["evaluation/rtpe-guidance-integration.js"])
    with pytest.raises(GuardError, match="dataset limit"):
        legacy.plan(perf_qa1, ["evaluation/evaluate-price-items.js"], extra={"NUM_LOOKUPS": "7"})
    plan = legacy.plan(resolve_target("qa1", suite="performance", dataset="dataset2", env={}), ["evaluation/large-batch-size-QA.js"])
    step = plan.steps[0]
    assert step.env["REALM"] == "qa1s1" and step.env["CLOUD"] == "congacloud" and "CODE" not in step.env
    assert step.secret_env == {"TOKEN": "evaluation access token requested at run time"} and not plan.cleanups


def test_run_always_runs_cleanups_and_passes_secrets_only_in_the_child_env(monkeypatch, tmp_path):
    calls = []
    monkeypatch.delenv("PRIVATE_KEY", raising=False)  # the child copies os.environ: a developer machine may export it

    def fake_run(cmd, cwd, env):
        calls.append((Path(cmd[-1]).relative_to(catalog.root()).as_posix(), env.get("CODE"), env.get("PRIVATE_KEY"),
                      env.get("TOKEN"), cwd))
        return type("R", (), {"returncode": 1 if cmd[-1].endswith("create-dimension-data.js") else 0})()

    monkeypatch.setattr(legacy.subprocess, "run", fake_run)
    monkeypatch.setattr(legacy.shutil, "which", lambda exe: exe)
    monkeypatch.setattr(legacy, "root", lambda: catalog.root())  # an existing folder; nothing is executed
    monkeypatch.setattr(report, "runs_dir", lambda: tmp_path / "runs")
    plan = legacy.plan(ec(), ["rtpe-e2e"])
    code = legacy.run(plan, {"PRIVATE_KEY_PATH": "C:/keys/privatekey.pem"}, allow_long=True)  # load-type steps: long
    assert code == 1
    assert [c[0] for c in calls] == ["RTPE-E2E/create-currency-data.js", "RTPE-E2E/create-dimension-data.js",
                                     "RTPE-E2E/delete-rtpe-data.js"]  # stops at the failure, cleanup still runs
    assert all(c[1] == plan.run_tag and c[2] == "C:/keys/privatekey.pem" for c in calls)
    assert all(Path(c[4]) == tmp_path / "runs" / plan.run_tag / "outputs" for c in calls)  # k6 runs from runs/<tag>
    assert all(plan.run_tag in " ".join(step.command) or "PRIVATE_KEY" not in " ".join(step.command) for step in plan.steps)
    with pytest.raises(GuardError, match="PRIVATE_KEY_PATH"):
        legacy.run(plan, {}, allow_long=True)
    calls.clear()
    tokens = legacy.plan(resolve_target("qa2", suite="performance", dataset="dataset2", env={}), ["evaluation/large-batch-size-QA.js"])
    assert legacy.run(tokens, {}, token_for=lambda service: f"tok-{service}", allow_long=True) == 0
    assert [c[:4] for c in calls] == [("evaluation/large-batch-size-QA.js", None, None, "tok-evaluation")]


def test_external_load_scenarios_count_as_long(monkeypatch, capsys):
    """User decision 2026-11-28: no long tests. The external suites set their own durations (unknown to the agent), so a
    live load-type k6 scenario or legacy script is refused before anything starts unless --allow-long; health and the
    k6 suite's own DRY_RUN rehearsal are not load runs."""
    import httpx

    from rtpe_qa import cli, longrun

    def refuse(*args, **kwargs):
        raise AssertionError("a refused run starts nothing and sends nothing")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    for module in (executors, legacy):
        monkeypatch.setattr(module.subprocess, "run", refuse)
        monkeypatch.setattr(module.shutil, "which", lambda exe: None)  # past the long-run guard: refused as not installed
    env = {"PRIVATE_KEY_PATH": "C:/keys/privatekey.pem"}
    for argv in (["k6-suite", "high-evaluate", "--realm", "qa2"], ["k6-legacy", "rtpe-load", "--realm", "qa2", "--service-account", "rtpe-ec"]):
        assert cli.main(argv + ["--live"], env=env) == 2
        err = capsys.readouterr().err
        assert "planned duration unknown (the external script sets it), counted as longer than 10 min" in err and "--allow-long" in err
        assert cli.main(argv + ["--live", "--allow-long"], env=env) == 2 and "not installed" in capsys.readouterr().err, argv
    assert cli.main(["k6-suite", "health", "--realm", "qa2", "--live"], env=env) == 2 and "not installed" in capsys.readouterr().err
    target = resolve_target("qa2", suite="performance", env={})
    with pytest.raises(longrun.LongRunError, match="k6 scenario high-evaluate"):
        executors.run(executors.k6_suite_plan(target, "high-evaluate", live=True, out_id=TAG), env)
    with pytest.raises(GuardError, match="not installed"):  # DRY_RUN=true: the suite's own rehearsal sends no load
        executors.run(executors.k6_suite_plan(target, "high-evaluate", live=False, out_id=TAG), env)
    tokens = legacy.plan(resolve_target("qa2", suite="performance", dataset="dataset2", env={}), ["evaluation/large-batch-size-QA.js"])
    with pytest.raises(longrun.LongRunError, match="evaluation/large-batch-size-QA.js"):
        legacy.run(tokens, {}, token_for=refuse)


def test_k6_smoke_creates_currencies_so_it_runs_live_only_on_rtpe_ec():
    """User decision 2026-11-27 (create no more currencies) and the user's choice of 2026-11-30 (k6 smoke on rtpe-ec,
    never control-developers): refused live elsewhere before anything starts; the suite's own DRY_RUN rehearsal runs
    anywhere. Every teardown DELETE is sent once and --env cannot change that."""
    default = resolve_target("qa2", suite="smoke", env={})
    with pytest.raises(GuardError, match="creates currencies"):
        executors.k6_suite_plan(default, "smoke", live=True, out_id=TAG)
    rehearsal = executors.k6_suite_plan(default, "smoke", live=False, out_id=TAG)
    assert rehearsal.env["DRY_RUN"] == "true" and not rehearsal.points
    target = executors.suite_target("smoke", "qa2", service_account="rtpe-ec", env={})
    plan = executors.k6_suite_plan(target, "smoke", live=True, out_id=TAG)
    assert plan.env["RTPE_SMOKE_DELETE_MAX_RETRIES"] == "1" and plan.points.endswith("k6-smoke.json")
    assert plan.command[2:6] == ["--summary-export", str(Path(plan.out_dir) / "summary-smoke.json"), "--out", f"json={plan.points}"]
    assert Path(plan.points).resolve().is_relative_to(report.runs_dir().resolve())
    with pytest.raises(GuardError, match="not allowed"):
        executors.k6_suite_plan(target, "smoke", live=True, extra={"RTPE_SMOKE_DELETE_MAX_RETRIES": "3"}, out_id=TAG)


def test_k6_smoke_results_per_operation_feed_verified_live(tmp_path, monkeypatch):
    """A live k6 smoke run writes k6's per-request points; each operation's last answer decides (earlier 'not yet'
    answers are expected), a read that only answered 404 before its create gets no verdict, token requests and unknown
    routes are not operations."""
    import json

    from rtpe_qa import cli_more, verified

    monkeypatch.setattr(report, "runs_dir", lambda: tmp_path / "runs")
    target = executors.suite_target("smoke", "qa2", service_account="rtpe-ec", env={})
    dim, lookup = target.service_base_url("dimension"), target.service_base_url("lookup")

    def point(method, url, status):
        return json.dumps({"type": "Point", "metric": "http_reqs",
                           "data": {"time": "t", "value": 1, "tags": {"method": method, "url": url, "status": str(status)}}})

    out = tmp_path / "runs" / TAG / "outputs"
    out.mkdir(parents=True)
    batch = f"{dim}/dimensions/name/{TAG}_DIM_1/aspects/name/LEVEL1/nodes/batch"
    (out / "k6-smoke.json").write_text("\n".join([
        point("POST", f"{target.auth_url}/api/login/oauth2/token", 200), point("POST", f"{dim}/dimensions", 201),
        point("GET", f"{lookup}/table/name/{TAG}_LOOKUP_1", 404), point("POST", batch, 404), point("POST", batch, 200),
        point("DELETE", f"{dim}/dimensions/name/{TAG}_DIM_1", 500), point("GET", f"{dim}/not-a-route", 404),
        json.dumps({"type": "Metric", "metric": "http_reqs", "data": {}})]) + "\n", encoding="utf-8")
    ops, unmatched = executors.k6_operation_results(out / "k6-smoke.json", target)
    assert {k: v["verdict"] for k, v in ops.items()} == {
        "dimension.createDimension": "pass", "dimension.createDimensionNodesBatch_4": "pass",
        "dimension.deleteDimension_1": "fail", "lookup.getTableMetadataByName": "absent"}
    assert unmatched == {"GET /not-a-route": 1} and ops["dimension.createDimensionNodesBatch_4"]["statuses"] == {"404": 1, "200": 1}
    plan = executors.ExecPlan("k6", str(out), [], {}, {}, True, str(out), points=str(out / "k6-smoke.json"))
    cli_more._k6_report(target, TAG, [("smoke", plan, 0)])
    rep = json.loads((tmp_path / "runs" / TAG / "k6-suite.json").read_text(encoding="utf-8"))
    assert rep["result"] == "fail" and rep["live"] and rep["who"]["service_account"] == "rtpe-ec"
    assert verified.extract(rep) == {"dimension.createDimension": {"k6:smoke": "pass"},
                                     "dimension.createDimensionNodesBatch_4": {"k6:smoke": "pass"},
                                     "dimension.deleteDimension_1": {"k6:smoke": "fail"}}


def test_external_executors_write_only_under_runs(monkeypatch):
    """User decision 2026-11-27: every file an external suite writes (reports, summaries, temp files) lands under the
    agent's runs/ folder; the suites' own folders are only read."""
    monkeypatch.setattr(executors, "playwright_installed", lambda: True)
    runs = report.runs_dir().resolve()
    plans = []
    target = resolve_target("qa2", suite="performance", env={})
    for scenarios in (["high-create", "high-evaluate"], ["health"]):
        steps, cleanups = executors.k6_sequence(scenarios, run_tag=None)
        _, p, c = executors.k6_plans(target, steps, cleanups, live=False)
        plans += p + c
    plans += legacy.plan(ec(), ["rtpe-e2e"]).steps + legacy.plan(ec(), ["rtpe-e2e"]).cleanups
    pw_target = resolve_target("qa2", suite="heavy", service_account="rtpe-ec", env={})
    plans += [executors.playwright_plan(pw_target, g, code=TAG) for g in ("verify", "gateway", "load", "delete")]
    for p in plans:
        out = Path(p.out_dir).resolve()
        assert out.is_relative_to(runs), p.command
        assert all(Path(p.env[k]).resolve().is_relative_to(out) for k in ("TEMP", "TMP", "TMPDIR")), p.command
        if p.tool in ("k6", "k6-legacy"):
            assert Path(p.cwd).resolve() == out and Path(p.command[-1]).is_absolute()
        else:  # Playwright: console reporter only, results under runs/ (the config's html reporter would write in the suite)
            assert "--reporter=line" in p.command and p.command[0] == "node"
            output = next(a for a in p.command if a.startswith("--output="))
            assert Path(output.split("=", 1)[1]).resolve().is_relative_to(out)
    monkeypatch.setattr(executors, "playwright_installed", lambda: False)
    with pytest.raises(GuardError, match="never installs dependencies"):
        executors.playwright_plan(pw_target, "verify", code=TAG)


# ----------------------------------------------------------------------------- k6 suite and Playwright runners


def test_k6_suite_sequences_name_data_with_the_run_tag():
    steps, cleanups = executors.k6_sequence(["high-create", "high-evaluate"], run_tag=None)
    assert steps == ["high-create", "high-evaluate"] and cleanups == ["high-delete"]
    for scenarios, tag, match in ((["high-delete"], None, "only as the cleanup"), (["high-delete"], TAG, "never takes --run-tag"),
                                  (["high-create"], TAG, "never takes --run-tag"), (["smoke-cleanup"], None, "blocked"),
                                  (["high-evaluate"], "QA1", "Invalid --run-tag")):
        with pytest.raises(GuardError, match=match):
            executors.k6_sequence(scenarios, run_tag=tag)
    assert executors.k6_sequence(["high-evaluate"], run_tag=TAG) == (["high-evaluate"], [])  # reading an earlier run's data
    target = resolve_target("qa2", suite="performance", env={})
    tag, plans, clean = executors.k6_plans(target, steps, cleanups, live=False)
    assert {p.env["RESOURCE_PREFIX"] for p in plans + clean} == {tag}
    _, alone, _ = executors.k6_plans(target, ["high-evaluate"], [], live=False)
    assert "RESOURCE_PREFIX" not in alone[0].env  # reads the suite's default data, not an empty new prefix
    for var in ("RESOURCE_PREFIX", "DIM_NAME", "CODE"):
        with pytest.raises(GuardError, match="not allowed"):
            executors.k6_suite_plan(target, "high-evaluate", live=False, extra={var: "DIM1"})


def test_playwright_sequences():
    assert executors.playwright_sequence(["load", "verify"], code=None)[:2] == (["load", "verify"], ["delete"])
    for groups, code, match in ((["delete"], None, "only after load"), (["delete"], TAG, "never takes --code"),
                                (["load"], TAG, "never takes --code"), (["verify"], "QABCD", "Invalid --code")):
        with pytest.raises(GuardError, match=match):
            executors.playwright_sequence(groups, code=code)
    assert executors.playwright_sequence(["verify", "gateway"], code=TAG)[0] == ["verify", "gateway"]
    steps, cleanups, notes = executors.playwright_sequence(["verify"], code=None)
    assert steps == ["verify"] and not cleanups and "finds nothing" in notes[0]
    groups = catalog.load("executors")["playwright_runner"]["groups"]
    specs = inventory.entries("playwright")
    assert all(any(fnmatch.fnmatch(f, pattern) for f in specs) for pattern in groups.values())


def test_playwright_never_runs_specs_that_touch_existing_data(monkeypatch):
    monkeypatch.setattr(executors, "playwright_installed", lambda: True)
    excluded = executors.playwright_excluded()
    assert {"tests/api/e2e/delete-uom-data.spec.ts", "tests/api/e2e/load-prod-uoms-data.spec.ts"} <= set(excluded)
    from rtpe_qa import policy

    writing = {f for g, w in catalog.load("executors")["playwright_runner"]["writes"].items() if w
               for f in executors.playwright_files(g)}
    for f in writing:  # what still runs: no excluded operation, every naming variable built from CODE
        facts = inventory.entries("playwright")[f]
        assert not [o for o in facts.get("ops", []) if o in policy.excluded()], f
        assert "literal" not in (facts.get("name_env") or {}).values(), f
    assert not set(excluded) & {f for g in catalog.load("executors")["playwright_runner"]["groups"] for f in executors.playwright_files(g)}
    ec_target = resolve_target("qa2", suite="heavy", service_account="rtpe-ec", env={})
    plan = executors.playwright_plan(ec_target, "delete", code=TAG)
    assert "tests/api/e2e/delete-uom-data.spec.ts" not in plan.command and plan.command[:3] == ["node", executors.PLAYWRIGHT_CLI, "test"]
    for var in ("VOLUME_CATEGORY_NAME", "CURR_NAME", "CODE", "PM_NAME"):
        with pytest.raises(GuardError, match="not allowed"):
            executors.playwright_plan(ec_target, "verify", code=TAG, extra={var: "Mass"})
