import pytest

from rtpe_qa.target import GuardError, NeedsChoice, canonical_realm, resolve_target

NO_ENV: dict[str, str] = {}


def test_aliases():
    assert canonical_realm("qa2")[0] == "staging"
    assert canonical_realm("QA1")[0] == "qa1s1"
    assert canonical_realm("staging")[1] == "qa2"


def test_qa2_is_proscloud_and_defaults_to_control_developers():
    t = resolve_target("qa2", suite="health", env=NO_ENV)
    assert t.realm == "staging" and t.cloud == "proscloud" and t.tier == "safe"
    assert t.service_account.name == "control-developers"
    assert t.service_account.id == "6d5d4823-43b5-47d7-b17e-0623d99f38a2"
    assert t.service_account.tenant_id == "16ec632f-7bb3-4b3d-8af8-d332088b9f2d"
    assert t.service_account.environment_id == "d783b71e-5977-481e-8bd8-e7bb1e2c5384"
    for suite in ("smoke", "functional", "e2e", "load", "performance"):
        assert resolve_target("qa1", suite=suite, env=NO_ENV).service_account.name == "control-developers"
    explicit = resolve_target("qa2", suite="health", service_account="smoke-test", env=NO_ENV)
    assert explicit.service_account.name == "smoke-test"
    assert t.login_host == "login.staging.proscloud.com"
    assert t.auth_url == "https://login.staging.proscloud.com"


def test_qa1_is_congacloud():
    t = resolve_target("qa1", suite="health", env=NO_ENV)
    assert t.realm == "qa1s1" and t.cloud == "congacloud"
    assert t.login_host == "login.qa1s1.congacloud.com"


def test_service_urls_follow_verified_behavior():
    t = resolve_target("qa2", suite="health", namespace="PODPPS", env=NO_ENV)
    assert t.service_base_url("evaluation") == "https://evaluation-pps.staging.proscloud.com/api"
    assert t.service_base_url("uom") == "https://uom.staging.proscloud.com/api"  # no -pps
    assert t.service_base_url("prontoui") == "https://rtpe.staging.proscloud.com/api"  # host is rtpe, no -pps
    pod = resolve_target("qa2", suite="health", namespace="pod", env=NO_ENV)
    assert pod.service_base_url("evaluation") == "https://evaluation.staging.proscloud.com/api"
    conga = resolve_target("qa1", suite="health", env=NO_ENV)
    assert conga.service_base_url("lookup") == "https://lookup-pps.qa1s1.congacloud.com/api"


def test_load_with_two_valid_accounts_uses_the_default():
    from rtpe_qa.target import candidates, choose

    found = candidates("staging", "safe", "load", "dataset1")
    assert {c.name for c in found} == {"control-developers", "global-platform-qe"}
    assert resolve_target("qa2", suite="load", dataset="dataset1", env=NO_ENV).service_account.name == "control-developers"
    # global-platform-qe needs the user's approval before every use: never a default, even without one
    assert choose(found, None, None).name == "control-developers"
    with pytest.raises(NeedsChoice) as info:  # several accounts that need no approval and no default: the user chooses
        choose(candidates("staging", "safe", "heavy"), None, None)
    assert {c.name for c in info.value.candidates} == {"rtpe-ec", "rtpe-ec2", "rtpe-ec3"}


def test_load_dataset2_has_a_single_account():
    t = resolve_target("qa2", suite="load", dataset="dataset2", env=NO_ENV)
    assert t.service_account.name == "control-developers"


def test_choice_by_name_or_guid_only_from_valid_candidates():
    t = resolve_target("qa2", suite="load", dataset="dataset1", service_account="global-platform-qe", env=NO_ENV)
    assert t.service_account.id == "50c19770-ed01-4451-8b21-c480d279f6e1"
    with pytest.raises(GuardError):
        resolve_target("qa2", suite="load", dataset="dataset1", service_account="00000000-0000-0000-0000-000000000000", env=NO_ENV)
    with pytest.raises(GuardError):  # a real account that does not suit the suite
        resolve_target("qa2", suite="load", dataset="dataset1", service_account="company-p", env=NO_ENV)


def test_customer_like_needs_companyp_chosen_explicitly():
    """company-p is the only customer_like account, and it needs the user's approval before every use (user decision
    2026-11-28; coordinator 2026-12-02): no default picks it, the refusal says so; chosen explicitly it resolves."""
    with pytest.raises(GuardError, match="company-p needs the user's approval before every use.*--approval <id>"):
        resolve_target("qa1", suite="customer_like", env=NO_ENV)
    t = resolve_target("qa1", suite="customer_like", service_account="company-p", env=NO_ENV)
    assert t.service_account.name == "company-p"
    assert "approval         : NEEDED, a live run is refused: company-p needs the user's approval" in t.describe()


def test_companyp_is_explicit_and_its_environment_is_per_realm():
    for realm in ("qa1", "qa2"):
        for suite in ("health", "smoke", "functional", "e2e"):
            assert resolve_target(realm, suite=suite, env=NO_ENV).service_account.name == "control-developers"
    qa2 = resolve_target("qa2", suite="functional", service_account="company-p", env=NO_ENV).service_account
    assert qa2.tenant_id == qa2.environment_id == "bdd00000-0000-0000-0000-bdd000000000"  # read live (by_realm.staging)
    qa1 = resolve_target("qa1", suite="e2e", service_account="company-p", env=NO_ENV).service_account
    assert qa1.tenant_id == "bdd00000-0000-0000-0000-bdd000000000" and qa1.environment_id == qa1.tenant_id  # read 2026-11-28
    with pytest.raises(GuardError, match="Only company-p fits"):  # its dataset alone never picks it
        resolve_target("qa2", suite="smoke", dataset="companyp-default", env=NO_ENV)
    assert resolve_target("qa2", suite="smoke", dataset="companyp-default", service_account="company-p",
                          env=NO_ENV).service_account.name == "company-p"
    for suite in ("heavy", "load"):  # never the EC pool, never load on its own
        with pytest.raises(GuardError):
            resolve_target("qa2", suite=suite, service_account="company-p", env=NO_ENV)


def test_heavy_uses_ec_pool_on_qa2_only():
    with pytest.raises(NeedsChoice) as info:
        resolve_target("qa2", suite="heavy", env=NO_ENV)
    assert {c.name for c in info.value.candidates} == {"rtpe-ec", "rtpe-ec2", "rtpe-ec3"}
    with pytest.raises(GuardError):
        resolve_target("qa1", suite="heavy", env=NO_ENV)


def test_realms_not_enabled_are_refused_even_with_allow_flags():
    env = {"ALLOW_PROD": "true", "ALLOW_PREVIEW": "true"}
    for realm in ("us1", "eu1s1", "us1-preview", "us0s1", "e1.eu1"):
        with pytest.raises(GuardError, match="not enabled"):
            resolve_target(realm, suite="health", env=env)


def test_prod_needs_allow_flag_and_only_smoke_account_and_suites():
    enabled = {"us1", "us1-preview", "e1.eu1"}
    with pytest.raises(GuardError, match="ALLOW_PROD"):
        resolve_target("us1", suite="health", env=NO_ENV, enabled=enabled)
    # the realm's own smoke account has no policy in the catalog: it counts as asking before every use (fail closed),
    # so it is never a default; chosen explicitly it resolves (preview and prod are out of scope: CLAUDE.md rule 2)
    with pytest.raises(GuardError, match="approval before every use"):
        resolve_target("us1", suite="health", env={"ALLOW_PROD": "true"}, enabled=enabled)
    prod_smoke = "2d88e8cd-5fa6-420d-b92b-f1f6402946dd"
    t = resolve_target("us1", suite="health", service_account=prod_smoke, env={"ALLOW_PROD": "true"}, enabled=enabled)
    assert t.service_account.id == prod_smoke and t.cloud == "proscloud"
    for suite in ("load", "performance", "heavy", "customer_like"):
        with pytest.raises(GuardError, match="not allowed in a prod"):
            resolve_target("us1", suite=suite, env={"ALLOW_PROD": "true"}, enabled=enabled)
    with pytest.raises(GuardError, match="ALLOW_PREVIEW"):
        resolve_target("us1-preview", suite="smoke", env=NO_ENV, enabled=enabled)
    preview_smoke = "2c07ca72-c0cd-4cc8-9023-c52cc342d130"
    p = resolve_target("us1-preview", suite="smoke", service_account=preview_smoke, env={"ALLOW_PREVIEW": "true"},
                       enabled=enabled)
    assert p.service_account.id == preview_smoke


def test_read_only_realm_only_allows_health():
    with pytest.raises(GuardError, match="read-only"):
        resolve_target("e1.eu1", suite="smoke", env={"ALLOW_PROD": "true"}, enabled={"e1.eu1"})


def test_bad_inputs():
    with pytest.raises(GuardError):
        canonical_realm("qa2; rm -rf")
    with pytest.raises(GuardError):
        canonical_realm("nope")
    with pytest.raises(GuardError):
        resolve_target("qa2", suite="health", namespace="XX", env=NO_ENV)
    with pytest.raises(GuardError):
        resolve_target("qa2", suite="bogus", env=NO_ENV)
    with pytest.raises(GuardError, match="belongs to"):
        resolve_target("qa2", suite="health", cloud="congacloud", env=NO_ENV)
