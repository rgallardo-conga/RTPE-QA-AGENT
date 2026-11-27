"""Legacy k6 scripts as executors (rtpe_qa.legacy) and the run-tag/cleanup semantics of the k6 suite and
Playwright runners. No network: k6/npx are never started (subprocess is replaced)."""

import fnmatch
import re

import pytest

from rtpe_qa import catalog, executors, inventory, legacy, openapi
from rtpe_qa.protected import RUN_TAG_RE, ProtectedDataError
from rtpe_qa.target import SUITES, GuardError, resolve_target

TAG = "QA202611271200ABCD"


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
    assert [s.command[-1] for s in plan.steps][:3] == ["RTPE-E2E/create-currency-data.js", "RTPE-E2E/create-dimension-data.js",
                                                         "RTPE-E2E/create-lookup-data.js"]
    assert [s.command[-1] for s in plan.cleanups] == ["RTPE-E2E/delete-rtpe-data.js"]
    for step in plan.steps + plan.cleanups:
        assert step.env["CODE"] == plan.run_tag and step.env["REALM"] == "staging" and step.env["CLOUD"] == "proscloud"
        assert "PRIVATE_KEY" not in step.env and "PRIVATE_KEY" in step.secret_env  # the key path only via the child env
    assert all(s.env.get("RATE") == "5" for s in plan.steps) and "RATE" not in plan.cleanups[0].env
    assert "deletes only objects named with CODE" in plan.describe()


def test_creators_get_their_cleanups_in_reverse_order():
    plan = legacy.plan(ec(), ["rtpe-data-operations"])
    assert [s.command[-1] for s in plan.cleanups] == ["RTPE/delete-evaluation-data.js", "RTPE/delete-lookup-data.js",
                                                      "RTPE/delete-conversion-data.js", "RTPE/delete-hierarchy-data.js",
                                                      "RTPE/delete-dimension-data.js"]


@pytest.mark.parametrize("items, extra, match", [
    (["RTPE/delete-rtpe-data.js"], {}, "pass --run-tag"),
    (["RTPE/evaluate-price-items.js"], {}, "after its creator"),
    (["RTPE/create-rtpe-data.js"], {"PRICING_METHOD": "PM1"}, "tuning knobs"),
    (["RTPE/create-rtpe-data.js"], {"CODE": "X"}, "set by the agent"),
    (["RTPE/create-rtpe-data.js"], {"PRIVATE_KEY": "x"}, "set by the agent"),
    (["evaluation/event-based-cache-eviction/update-lookup-items.js"], {}, "blocked"),
    (["uom/load-uoms.js"], {}, "blocked"),
    (["nope.js"], {}, "not a cataloged"),
])
def test_refusals(items, extra, match):
    with pytest.raises(GuardError, match=match):
        legacy.plan(ec(), items, extra=extra)


def test_deletes_only_with_the_run_tag_of_the_data_and_never_bulk():
    plan = legacy.plan(ec(), ["RTPE/delete-rtpe-data.js"], run_tag=TAG)
    assert not plan.steps and plan.cleanups[0].env["CODE"] == TAG and plan.reused_tag
    with pytest.raises(GuardError, match="Invalid run tag"):
        legacy.plan(ec(), ["RTPE/delete-rtpe-data.js"], run_tag="PPPPPP")
    script = legacy.scripts()["conversion/bridge-currency-conversions/delete-all-currencies.js"]
    with pytest.raises(GuardError, match="blocked"):
        legacy.check_script(script, ec())
    unblocked = legacy.Script(**{**script.__dict__, "blocked": None})
    with pytest.raises(ProtectedDataError, match="bulk_never"):
        legacy.check_script(unblocked, ec())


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


def test_run_always_runs_cleanups_and_passes_secrets_only_in_the_child_env(monkeypatch):
    calls = []

    def fake_run(cmd, cwd, env):
        calls.append((cmd[-1], env.get("CODE"), env.get("PRIVATE_KEY"), env.get("TOKEN")))
        return type("R", (), {"returncode": 1 if cmd[-1].endswith("create-dimension-data.js") else 0})()

    monkeypatch.setattr(legacy.subprocess, "run", fake_run)
    monkeypatch.setattr(legacy.shutil, "which", lambda exe: exe)
    monkeypatch.setattr(legacy, "root", lambda: catalog.root())  # an existing folder; nothing is executed
    plan = legacy.plan(ec(), ["rtpe-e2e"])
    code = legacy.run(plan, {"PRIVATE_KEY_PATH": "C:/keys/privatekey.pem"})
    assert code == 1
    assert [c[0] for c in calls] == ["RTPE-E2E/create-currency-data.js", "RTPE-E2E/create-dimension-data.js",
                                     "RTPE-E2E/delete-rtpe-data.js"]  # stops at the failure, cleanup still runs
    assert all(c[1] == plan.run_tag and c[2] == "C:/keys/privatekey.pem" for c in calls)
    assert all(plan.run_tag in " ".join(step.command) or "PRIVATE_KEY" not in " ".join(step.command) for step in plan.steps)
    with pytest.raises(GuardError, match="PRIVATE_KEY_PATH"):
        legacy.run(plan, {})
    calls.clear()
    tokens = legacy.plan(resolve_target("qa2", suite="performance", dataset="dataset2", env={}), ["evaluation/large-batch-size-QA.js"])
    assert legacy.run(tokens, {}, token_for=lambda service: f"tok-{service}") == 0
    assert calls == [("evaluation/large-batch-size-QA.js", None, None, "tok-evaluation")]


# ----------------------------------------------------------------------------- k6 suite and Playwright runners


def test_k6_suite_sequences_name_data_with_the_run_tag():
    steps, cleanups = executors.k6_sequence(["high-create", "high-evaluate"], run_tag=None)
    assert steps == ["high-create", "high-evaluate"] and cleanups == ["high-delete"]
    with pytest.raises(GuardError, match="--run-tag"):
        executors.k6_sequence(["high-delete"], run_tag=None)
    target = resolve_target("qa2", suite="performance", env={})
    tag, plans, clean = executors.k6_plans(target, steps, cleanups, live=False)
    assert {p.env["RESOURCE_PREFIX"] for p in plans + clean} == {tag}
    _, alone, _ = executors.k6_plans(target, ["high-evaluate"], [], live=False)
    assert "RESOURCE_PREFIX" not in alone[0].env  # reads the suite's default data, not an empty new prefix
    with pytest.raises(GuardError, match="not allowed"):
        executors.k6_suite_plan(target, "high-evaluate", live=False, extra={"RESOURCE_PREFIX": "DIM1"})


def test_playwright_sequences():
    assert executors.playwright_sequence(["load", "verify"], code=None)[:2] == (["load", "verify"], ["delete"])
    with pytest.raises(GuardError, match="--code"):
        executors.playwright_sequence(["delete"], code=None)
    steps, cleanups, notes = executors.playwright_sequence(["verify"], code=None)
    assert steps == ["verify"] and not cleanups and "finds nothing" in notes[0]
    groups = catalog.load("executors")["playwright_runner"]["groups"]
    specs = inventory.entries("playwright")
    assert all(any(fnmatch.fnmatch(f, pattern) for f in specs) for pattern in groups.values())
