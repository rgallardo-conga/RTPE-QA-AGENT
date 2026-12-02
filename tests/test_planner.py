"""`rtpe-qa test` planner (rtpe_qa.planner). Dry runs only: nothing is sent and no process is started."""

import pytest

from rtpe_qa import cli, cli_more, planner
from rtpe_qa.longrun import LongRunError
from rtpe_qa.target import GuardError


@pytest.fixture(autouse=True)
def no_processes(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a dry run must not start any process")

    for module in ("rtpe_qa.executors", "rtpe_qa.legacy", "rtpe_qa.load"):
        monkeypatch.setattr(f"{module}.subprocess.run", refuse)
    monkeypatch.setattr("rtpe_qa.executors.playwright_installed", lambda: True)  # machine-independent plans


def plan(**kw):
    return planner.plan_test(**{"realm": "qa2", **kw})


def test_contract_uses_the_sweep_for_one_operation():
    p = plan(service="lookup", operation_id="getTableMetadataByName", test_type="contract")
    assert p.chosen.asset.id == "sweep"
    assert p.chosen.argv[:5] == ["sweep", "--service", "lookup", "--operation", "getTableMetadataByName"]
    assert p.chosen.target.realm == "staging" and p.chosen.target.service_account.name == "control-developers"
    text = planner.format_plan(p)
    for label in ("realm", "cloud / tier", "tenant", "environment", "service account", "dataset", "command"):
        assert f"\n{label:<17}: " in text, label
    assert "retrieve_lookup_record" in text  # business action from components/


def test_path_and_types_pick_the_agent_first():
    p = plan(service="lookup", path="GET /table/name/LOOKUP1", test_type="functional")
    assert p.operations[0].operation_id == "getTableMetadataByName" and p.chosen.asset.id == "probe-lookup"
    perf = plan(service="evaluation", operation_id="getValues", test_type="performance")
    assert perf.chosen.asset.id == "load:evaluation-dataset1"
    assert perf.chosen.argv[:4] == ["load", "--profile", "baseline", "--workload"] and "--rate" in perf.chosen.argv
    soak = plan(service="evaluation", operation_id="getValues", test_type="soak")
    assert soak.chosen.argv[2] == "soak" and "4h" in soak.chosen.argv
    e2e = plan(service="dimension", operation_id="createDimension", test_type="e2e")
    assert e2e.chosen.asset.id.startswith("recipe:lifecycle-")  # e2e-mini runs only with rtpe-ec: not the default account
    assert e2e.chosen.target.service_account.name == "control-developers"
    assert any(c.asset.id == "recipe:e2e-mini" for c in e2e.alternatives)
    ec = plan(service="dimension", operation_id="createDimension", test_type="e2e", service_account="rtpe-ec")
    assert ec.chosen.asset.id == "recipe:e2e-mini" and ec.chosen.target.service_account.name == "rtpe-ec"


def test_mass_writes_under_load_go_to_an_ec_account():
    p = plan(service="dimension", operation_id="createDimension", test_type="load")
    assert p.chosen.asset.suite == "heavy" and p.chosen.target.service_account.name == "rtpe-ec"
    assert p.chosen.account_choice == ["rtpe-ec", "rtpe-ec2", "rtpe-ec3"]
    assert any("cleanup always runs" in n for n in p.chosen.notes)
    args = cli.build_parser().parse_args(["test", "--service", "dimension", "--operation", "createDimension", "--type", "load",
                                          "--realm", "qa2", "--live"])
    with pytest.raises(GuardError, match="choose one with --service-account"):
        cli_more.run(args, {})


def test_dataset_restricts_the_executors():
    p = plan(service="evaluation", operation_id="getValues", test_type="load", realm="qa1", dataset="dataset2")
    assert p.chosen.asset.id == "legacy:evaluation/large-batch-size-QA.js" and p.chosen.dataset == "dataset2"
    assert any(c.asset.id == "load:evaluation-dataset1" and "does not read dataset2" in c.problem for c in p.unusable)


def test_service_wide_plan_lists_a_cover_set():
    p = plan(service="conversion", test_type="e2e")
    assert p.service_wide and len(p.cover) >= 2 and p.cover[0] is p.chosen
    covered = set().union(*(c.asset.ops for c in p.cover))
    assert {o.key for o in p.operations} - covered == {o.key for o in p.uncovered}
    assert "whole service" in planner.format_plan(p)


def test_nothing_covers_ui_and_forbidden_operations(capsys):
    assert cli.main(["test", "--service", "prontoui", "--type", "ui", "--realm", "qa2"], env={}) == 0  # dry run plans it
    out = capsys.readouterr().out
    assert "ui:lookup-page" in out and "ui run --realm qa2" in out and "rtpe-qa ui login" in out
    assert cli.main(["test", "--service", "uom", "--type", "ui", "--realm", "qa2"], env={}) == 2  # no page for uom
    p = plan(service="lookup", operation_id="truncateTable", test_type="e2e")
    assert p.chosen is None and "excluded by rule (forbidden)" in p.suggestions[0] and "never sends it" in p.suggestions[0]
    p = plan(service="uom", operation_id="UpdateProductUom", test_type="functional")
    assert p.chosen is None and any("add a recipe step" in s and "only reads" in s for s in p.suggestions)
    assert any("rtpe-qa example uom UpdateProductUom" in s for s in p.suggestions)


def test_planner_never_offers_blocked_executors_or_writers_with_an_earlier_tag():
    """Blocked scripts and excluded Playwright specs are never chosen; an earlier run's tag only reaches readers."""
    from rtpe_qa import coverage

    blocked = {a.id for a in coverage.assets() if a.blocked}
    for service, op_id, test_type in (("evaluation", "deleteByName", "e2e"), ("conversion", "deleteCurrency", "e2e"),
                                      ("uom", "DeleteCategory", "e2e"), ("dimension", "deleteDimension_1", "load")):
        p = plan(service=service, operation_id=op_id, test_type=test_type)
        offered = ([p.chosen] if p.chosen else []) + p.alternatives + p.cover
        assert not {c.asset.id for c in offered} & blocked, (service, op_id)
    p = plan(service="dimension", operation_id="createDimension", test_type="e2e", run_tag="QA202611271200ABCD")
    assert p.chosen is None and all("earlier" in c.problem for c in p.unusable if c.asset.writes)
    reads = plan(service="evaluation", operation_id="getValues", test_type="load", run_tag="QA202611271200ABCD")
    assert reads.chosen is not None and not reads.chosen.asset.writes


def test_companyp_and_the_account_gap_in_plans():
    """User 2026-11-27: company-p for companyp-default tests and, chosen explicitly, for the run-tagged lifecycles;
    control-developers stays the default. qa2 2026-11-28: unit categories need company-p (account gap). User decision
    2026-11-28 (coordinator 2026-12-02: every default): company-p asks before every use, so no plan picks it by itself;
    chosen explicitly, the plan shows whether the approval given covers the planned command and carries it."""
    companyp = "bdd00000-0000-0000-0000-bdd000000000"
    by_itself = plan(service="evaluation", operation_id="getValues", test_type="smoke", dataset="companyp-default")
    assert by_itself.chosen is None
    assert any(c.asset.id == "recipe:companyp-smoke" and "company-p fits" in c.problem and "--approval <id>" in c.problem
               for c in by_itself.unusable)
    p = plan(service="evaluation", operation_id="getValues", test_type="smoke", dataset="companyp-default",
             service_account="company-p")
    assert p.chosen.asset.id == "recipe:companyp-smoke" and p.chosen.target.service_account.name == "company-p"
    text = planner.format_plan(p)
    assert p.chosen.target.service_account.environment_id == companyp and f"tenant           : {companyp}" in text
    assert "approval         : NEEDED, a live run is refused" in text and "recipe:companyp-smoke" in text
    table = plan(service="lookup", operation_id="createTableMetadata", test_type="e2e")
    assert table.chosen.asset.datasets == ("dataset1", "companyp-default") and table.chosen.dataset == "dataset1"
    assert table.chosen.target.service_account.name == "control-developers"
    assert any("also valid with --service-account" in n and "company-p (CompanyP) [the user's approval first" in n
               for n in table.chosen.notes)
    own = plan(service="lookup", operation_id="createTableMetadata", test_type="e2e", service_account="company-p")
    assert own.chosen.asset.id == table.chosen.asset.id and own.chosen.dataset == "companyp-default"
    assert own.chosen.argv[-2:] == ["--service-account", "company-p"]
    approved = plan(service="lookup", operation_id="createTableMetadata", test_type="e2e", service_account="company-p",
                    approval="some-approval")
    assert approved.chosen.argv[-4:] == ["--service-account", "company-p", "--approval", "some-approval"]
    qa1 = plan(service="lookup", operation_id="createTableMetadata", test_type="e2e", realm="qa1", service_account="company-p")
    assert qa1.chosen.target.service_account.environment_id == companyp  # read live in qa1 on 2026-11-28 (whoami)
    gap = plan(service="conversion", operation_id="upsertCategory", test_type="e2e")
    assert all(c.asset.id != "recipe:lifecycle-conversion-units" for c in [*([gap.chosen] if gap.chosen else []), *gap.alternatives])
    assert any(c.asset.id == "recipe:lifecycle-conversion-units" and "company-p fits" in c.problem for c in gap.unusable)
    chosen = plan(service="conversion", operation_id="upsertCategory", test_type="e2e", service_account="company-p")
    assert chosen.chosen.asset.id == "recipe:lifecycle-conversion-units"
    assert chosen.chosen.argv[-2:] == ["--service-account", "company-p"]
    refused = plan(service="conversion", operation_id="upsertCategory", test_type="e2e", service_account="control-developers")
    assert any(c.asset.id == "recipe:lifecycle-conversion-units" and "account gap" in c.problem
               and "only with the user's approval" in c.problem for c in refused.unusable)
    pw = plan(service="dimension", operation_id="createAspect_1", test_type="e2e", realm="qa1",
              executor="pw:load")  # qa1s1: the suite accepts only company-p and smoke-test (env.ts REALM_RULES)
    assert pw.chosen is None and any("company-p, smoke-test need the user's approval" in c.problem for c in pw.unusable)


def test_live_runs_the_planned_command(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "main", lambda argv, env=None: seen.append(argv) or 0)
    args = cli.build_parser().parse_args(["test", "--service", "lookup", "--operation", "getTableMetadataByName",
                                          "--type", "contract", "--realm", "qa2", "--live"])
    assert cli_more.run(args, {}) == 0
    assert seen == [["sweep", "--service", "lookup", "--operation", "getTableMetadataByName", "--realm", "qa2",
                     "--namespace", "PODPPS", "--live"]]


def test_long_load_steps_need_the_users_explicit_request(monkeypatch):
    """User decision 2026-11-28: no long tests. The plan shows the duration; a live step longer than 10 min (5 min for
    control-developers), or of unknown duration (external load scenarios), is refused before any step runs;
    --allow-long reaches only that step."""
    perf = plan(service="evaluation", operation_id="getValues", test_type="performance")
    assert perf.chosen.long and perf.chosen.duration_s == 660 and any("long run" in n for n in perf.chosen.notes)
    assert "\nduration         : 11m (long: > 5 min, live only with --allow-long)" in planner.format_plan(perf)
    spike = plan(service="evaluation", operation_id="getValues", test_type="spike")
    assert spike.chosen.long and spike.chosen.duration_s == 380  # over control-developers' 5 min
    heavy = plan(service="dimension", operation_id="createDimension", test_type="load", service_account="rtpe-ec")
    assert heavy.chosen.long and heavy.chosen.duration_s is None  # the external script sets it: unknown, so long
    seen = []
    monkeypatch.setattr(cli, "main", lambda argv, env=None: seen.append(argv) or 0)

    def live(*extra, service="evaluation", op="getValues", test_type="performance"):
        argv = ["test", "--service", service, "--operation", op, "--type", test_type, "--realm", "qa2", "--live", *extra]
        return cli_more.run(cli.build_parser().parse_args(argv), {})

    with pytest.raises(LongRunError, match="planned duration 11m is longer than 5 min"):
        live()
    with pytest.raises(LongRunError, match="planned duration 6m20s is longer than 5 min"):
        live(test_type="spike")
    with pytest.raises(LongRunError, match="counted as longer than 10 min"):
        live("--service-account", "rtpe-ec", service="dimension", op="createDimension", test_type="load")
    with pytest.raises(LongRunError):  # service-wide: every step is checked before the first one runs
        cli_more.run(cli.build_parser().parse_args(["test", "--service", "uom", "--type", "performance", "--realm", "qa2", "--live"]), {})
    assert seen == []
    assert live("--allow-long") == 0 and seen[-1][:3] == ["load", "--profile", "baseline"] and seen[-1][-2:] == ["--live", "--allow-long"]
    assert live("--allow-long", test_type="spike") == 0 and seen[-1][-2:] == ["--live", "--allow-long"]


def test_k6_smoke_is_planned_with_rtpe_ec_because_it_creates_currencies():
    """The k6 suite's smoke scenario creates currencies: planned with the account its unblocked_for names (rtpe-ec,
    qa2), never the default; in qa1 nothing lifts the restriction."""
    p = plan(service="dimension", operation_id="upsertDimensionIndexV2_1", test_type="smoke")
    assert p.chosen.asset.id == "k6:smoke" and p.chosen.target.service_account.name == "rtpe-ec"
    assert p.chosen.argv[-2:] == ["--service-account", "rtpe-ec"] and any("creates currencies" in n for n in p.chosen.notes)
    qa1 = plan(service="dimension", operation_id="upsertDimensionIndexV2_1", test_type="smoke", realm="qa1")
    assert any(c.asset.id == "k6:smoke" and "creates currencies" in c.problem for c in qa1.unusable)
    mine = plan(service="dimension", operation_id="upsertDimensionIndexV2_1", test_type="smoke", service_account="control-developers")
    assert any(c.asset.id == "k6:smoke" and "creates currencies" in c.problem for c in mine.unusable)


def test_pipeline_offers_the_planner_with_every_test_type():
    import yaml

    from rtpe_qa import catalog
    from rtpe_qa.coverage import type_catalog

    data = yaml.safe_load((catalog.root() / "pipelines" / "rtpe-qa-agent.yml").read_text(encoding="utf-8"))
    params = {p["name"]: p for p in data["parameters"]}
    assert "test" in params["TEST"]["values"] and "k6-legacy" in params["TEST"]["values"]
    assert params["TEST_TYPE"]["values"] == list(type_catalog()["types"])


def test_cli_dry_runs_of_the_new_commands(capsys):
    for argv in (["test", "--service", "evaluation", "--operation", "getValues", "--type", "smoke", "--realm", "qa1"],
                 ["k6-legacy", "rtpe-load", "--realm", "qa2", "--service-account", "rtpe-ec"],
                 ["k6-legacy", "--list"], ["k6-suite", "smoke", "--realm", "qa2"],
                 ["playwright", "load", "verify", "--realm", "qa2", "--service-account", "rtpe-ec"],
                 ["matrix"], ["components", "--validate"], ["inventory"]):
        assert cli.main(argv, env={}) == 0, argv
    out = capsys.readouterr().out
    assert "DRY_RUN" in out and "RTPE/delete-rtpe-data.js" in out and "CODE (run tag)" in out
    assert cli.main(["k6-legacy", "conversion/bridge-currency-conversions/delete-all-currencies.js", "--realm", "qa2"], env={}) == 2
    assert cli.main(["playwright", "delete", "--realm", "qa2", "--service-account", "rtpe-ec"], env={}) == 2
