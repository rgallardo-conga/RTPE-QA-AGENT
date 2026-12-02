import pytest

from rtpe_qa import cli
from rtpe_qa.capacity import check_rate, limit_rps, ramp, service_entry
from rtpe_qa.target import GuardError, resolve_target


def test_capacity_covers_the_six_realms():
    from rtpe_qa import catalog

    assert set(catalog.load("capacity")["realms"]) == {"staging", "qa1s1", "us0s1", "eu0s1", "us1s1", "eu1s1"}


def test_entries_resolve_by_alias_and_namespace():
    qa2 = service_entry("qa2", "evaluation", "PODPPS")
    assert qa2["observed"]["replicas"] == 6 and qa2["budget"]["ceiling_rps"] > 0
    qa1 = service_entry("qa1", "evaluation", "POD")  # pods1 in congacloud
    assert qa1["observed"]["replicas"] == 3
    with pytest.raises(GuardError):
        service_entry("qa2", "nope", "POD")


def test_rate_check_on_safe_realm():
    target = resolve_target("qa2", suite="load", dataset="dataset2", env={})
    limit = limit_rps("staging", "evaluation", "PODPPS")
    assert check_rate(target, "evaluation", limit / 2) == limit
    with pytest.raises(GuardError, match="above the budget ceiling"):
        check_rate(target, "evaluation", limit * 3)
    assert check_rate(target, "evaluation", limit * 3, allow_above_budget=True) == limit


def test_unknown_cost_uses_a_small_limit():
    assert limit_rps("qa1", "uom", "PODPPS") == 5.0


def test_no_load_in_preview_or_prod():
    preview_smoke = "2c07ca72-c0cd-4cc8-9023-c52cc342d130"  # the realm's own smoke account: never a default (no policy)
    target = resolve_target("us0s1", suite="smoke", service_account=preview_smoke, env={"ALLOW_PREVIEW": "true"},
                            enabled={"us0s1"})
    with pytest.raises(GuardError, match="not allowed in a preview"):
        check_rate(target, "lookup", 1)


def test_ramp_ends_at_ceiling():
    assert ramp(29, 106.3) == [29, 43.5, 65.2, 97.9, 106.3]
    assert ramp(200, 100) == [100]
    with pytest.raises(ValueError):
        ramp(0, 10)


def test_cli_capacity(capsys):
    assert cli.main(["capacity", "--realm", "qa2", "--service", "evaluation"], env={}) == 0
    out = capsys.readouterr().out
    assert "evaluation-service/podpps" in out and "lookup-service" not in out
    assert cli.main(["capacity", "--realm", "us1s1"], env={}) == 0
    assert "informative only" in capsys.readouterr().out
