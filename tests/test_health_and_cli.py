import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rtpe_qa import cli
from rtpe_qa.auth import TokenProvider
from rtpe_qa.components import health_check
from rtpe_qa.doctor import exit_code, run_doctor
from rtpe_qa.http import Http
from rtpe_qa.observability.prometheus import for_realm
from rtpe_qa.target import resolve_target


@pytest.fixture()
def key_path(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "privatekey.pem"
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return str(path)


def test_plan_has_22_requests_across_6_services():
    plan = health_check.build_plan(resolve_target("qa2", suite="health", env={}))
    assert len(plan) == 22
    assert {p.service for p in plan} == {"dimension", "lookup", "evaluation", "conversion", "uom", "prontoui"}
    assert all(p.method == "GET" for p in plan)
    urls = {p.url for p in plan}
    assert "https://dimension-pps.staging.proscloud.com/api/dimensions" in urls
    assert "https://uom.staging.proscloud.com/api/pop/uom/standard/unit" in urls
    assert "https://rtpe.staging.proscloud.com/api/gateway/lookup" in urls


def _live_http(fail_path=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        assert request.headers["authorization"].startswith("Bearer ")
        return httpx.Response(500 if fail_path and request.url.path.endswith(fail_path) else 200, json={})

    return Http(dry_run=False, transport=httpx.MockTransport(handler))


def test_live_run_all_pass_and_one_failure(key_path):
    target = resolve_target("qa1", suite="health", env={})
    for fail, expected in ((None, 22), ("/formula/type", 21)):
        http = _live_http(fail)
        tokens = TokenProvider(target, http, dry_run=False, key_path=key_path)
        results = health_check.run(target, http, tokens)
        assert sum(r.ok for r in results) == expected
        assert all(str(c.url).startswith("https://") for c in http.calls)


def test_failure_detail_shows_source_and_redacted_body(key_path):
    target = resolve_target("qa2", suite="health", env={})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        if request.url.path.endswith("/table"):
            return httpx.Response(
                500,
                headers={"server": "envoy", "x-request-id": "req-123"},
                json={"code": 500, "message": "There was an error processing your request. It has been logged (ID e0a8)", "token": "s" * 30},
            )
        return httpx.Response(200, json={})

    http = Http(dry_run=False, transport=httpx.MockTransport(handler))
    results = health_check.run(target, http, TokenProvider(target, http, dry_run=False, key_path=key_path))
    failed = [r for r in results if not r.ok]
    assert len(failed) == 1
    detail = failed[0].detail
    assert "server=envoy" in detail and "x-request-id=req-123" in detail and "ID e0a8" in detail
    assert "s" * 30 not in detail
    text = health_check.summarize(results)
    assert "GET https://lookup-pps.staging.proscloud.com/api/table" in text and "21/22" in text


def test_known_issues_are_reported_as_known_not_fail(key_path, approvals):
    from rtpe_qa.tools import tenancy

    target = resolve_target("qa2", suite="health", env={})  # Control Developers tenant

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        if request.url.path.endswith(("/api/table", "/api/gateway/lookup")):
            return httpx.Response(500, json={"code": 500, "message": "logged (ID x)"})
        return httpx.Response(200, json={})

    http = Http(dry_run=False, transport=httpx.MockTransport(handler))
    results = health_check.run(target, http, TokenProvider(target, http, dry_run=False, key_path=key_path))
    text = health_check.summarize(results)
    assert text.count("KNOWN") == 2 and "FAIL " not in text
    assert "20/22 checks passed, 2 known issues (lookup-list-500-control-developers), 0 new failures" in text
    assert health_check.all_failures_known(results)

    smoke = resolve_target("qa2", suite="health", service_account="smoke-test", env={})
    http2 = Http(dry_run=False, transport=httpx.MockTransport(handler))
    with tenancy.live_use("health", approvals("t-health", {"smoke-test": ["staging"]}, commands=["health"])):
        results2 = health_check.run(smoke, http2, TokenProvider(smoke, http2, dry_run=False, key_path=key_path))
    assert not health_check.all_failures_known(results2)  # same failure in another tenant is NEW


def test_account_gap_services_are_never_requested_and_are_not_failures(key_path, approvals):
    """qa2 2026-11-28: company-p gets no token for the rtpe application (prontoui), an account gap (verified-behavior
    company-p-prontoui-account-gap): no token request and no call for it, the other services run."""
    import dataclasses

    from rtpe_qa import verified
    from rtpe_qa.auth import AuthError
    from rtpe_qa.tools import tenancy

    target = resolve_target("qa2", suite="health", service_account="company-p", env={})
    assert target.service_account.denied_reason("prontoui") and not target.service_account.denied_reason("lookup")
    assert not resolve_target("qa1", suite="health", service_account="company-p", env={}).service_account.denied  # not seen in qa1
    assert not resolve_target("qa2", suite="health", env={}).service_account.denied
    http = _live_http()
    tokens = TokenProvider(target, http, dry_run=False, key_path=key_path)
    with pytest.raises(AuthError, match="account gap"):
        tokens.token("prontoui")
    assert http.calls == []  # refused before any request
    with tenancy.live_use("health", approvals("t-gap", {"company-p": ["staging"]}, commands=["health"])):
        results = health_check.run(target, http, tokens)
    gaps = [r for r in results if r.gap]
    assert {r.request.service for r in gaps} == {"prontoui"} and len(gaps) == 5
    assert not any(str(c.url).startswith("https://rtpe.") for c in http.calls)
    text = health_check.summarize(results)
    assert health_check.all_failures_known(results) and "17/22 checks passed, 5 not sent (account gap" in text and "FAIL " not in text
    report = {"live": True, "kind": "health", "data": [dataclasses.asdict(r) for r in results]}
    assert {k.split(".")[0] for k in verified.extract(report)} == {"dimension", "lookup", "evaluation", "conversion", "uom"}


def test_cli_health_dry_run_sends_nothing(capsys):
    code = cli.main(["health", "--realm", "qa2"], env={})
    out = capsys.readouterr().out
    assert code == 0 and "DRY_RUN: nothing was sent. 22 requests planned" in out
    assert "service account  : control-developers (6d5d4823-43b5-47d7-b17e-0623d99f38a2)" in out
    assert "tenant           : 16ec632f-7bb3-4b3d-8af8-d332088b9f2d" in out


def test_cli_guards_return_exit_code_2(capsys):
    assert cli.main(["health", "--realm", "us1"], env={"ALLOW_PROD": "true"}) == 2
    assert "not enabled" in capsys.readouterr().err


def test_cli_realms_and_accounts(capsys):
    assert cli.main(["realms"], env={}) == 0
    out = capsys.readouterr().out
    assert "qa1s1" in out and "staging" in out and "us1" not in out.replace("qa1s1", "")
    assert cli.main(["accounts", "--realm", "qa2", "--suite", "load", "--dataset", "dataset1"], env={}) == 0
    assert "control-developers" in capsys.readouterr().out


def test_doctor_offline_reports_missing_key_without_leaking(key_path):
    checks = run_doctor("qa2", offline=True, env={})
    by_name = {c.name: c for c in checks}
    assert by_name["catalogs"].status == "OK" and by_name["target"].status == "OK"
    assert by_name["private key"].status == "FAIL" and exit_code(checks) == 1
    ok = run_doctor("qa2", offline=True, env={"PRIVATE_KEY_PATH": key_path})
    assert {c.name: c for c in ok}["private key"].detail.endswith("privatekey.pem")
    assert exit_code(ok) == 0


def test_doctor_online_with_mocked_network(key_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/v1/query"):
            return httpx.Response(200, json={"status": "success", "data": {"result": [{"value": [1, "810"]}]}})
        return httpx.Response(200, json={})

    checks = run_doctor(
        "qa2", env={"PRIVATE_KEY_PATH": key_path}, http=Http(dry_run=False, transport=httpx.MockTransport(handler))
    )
    assert exit_code(checks) == 0
    assert {c.name: c for c in checks}["prometheus"].detail == "810 targets up"


def test_prometheus_urls_per_realm():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "success", "data": ["a_metric", "k6_http_req_duration_p95"]})

    http = Http(dry_run=False, transport=httpx.MockTransport(handler))
    qa2 = for_realm("staging", http, {"GRAFANA_TOKEN": "g" * 20})
    assert qa2.metric_names("^k6_") == ["k6_http_req_duration_p95"]
    assert str(seen[-1].url) == (
        "https://grafana.proscloud.com/api/datasources/proxy/uid/P03344630AB061211/api/v1/label/__name__/values"
    )
    assert seen[-1].headers["authorization"] == "Bearer " + "g" * 20
    for_realm("qa1s1", http, {}).label_values("job")
    assert str(seen[-1].url) == "https://prometheus.qa1s1.congacloud.com/api/v1/label/job/values"
    assert "authorization" not in seen[-1].headers


def test_only_the_qa1_and_qa2_prometheus_can_be_read(monkeypatch):
    """Coordinator instruction 2026-12-01: preview, prod and global datasources are out of scope, read-only
    observability included; PromClient itself refuses any other base (scratch scripts too)."""
    from rtpe_qa import catalog
    from rtpe_qa.observability.prometheus import PromClient, PromError

    http = Http(dry_run=False, transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    for key in ("us1", "us1-preview", "prod", "usc-prometheus"):
        with pytest.raises(PromError):
            for_realm(key, http, {})
    for base in ("https://grafana.proscloud.com/api/datasources/proxy/uid/P4A00BDC24C7CE59C",   # usc-prometheus (global)
                 "https://grafana.proscloud.com/api/datasources/proxy/uid/PB921ECF027D98C09",   # US1 Production
                 "https://prometheus.us1-preview.proscloud.com"):
        with pytest.raises(PromError):
            PromClient(base, http)
    obs = catalog.load("observability")
    endpoints = {**obs["prometheus_endpoints"], "us1": {"kind": "direct", "base": "https://prometheus.us1.example"}}
    monkeypatch.setattr(catalog, "load", lambda name: {**obs, "prometheus_endpoints": endpoints} if name == "observability" else {})
    with pytest.raises(PromError):  # a new catalog entry is not enough: the code lists the two allowed ones
        for_realm("us1", http, {})
    assert sorted(obs["prometheus_endpoints"]) == ["qa1s1", "staging"]


def test_doctor_cli_reads_the_key_path_of_rtpe_qa_local_yaml(key_path, monkeypatch, capsys):
    from rtpe_qa import localsettings

    monkeypatch.setattr(localsettings, "load", lambda: {"PRIVATE_KEY_PATH": key_path})
    assert cli.main(["doctor", "--realm", "qa2", "--offline"], env={}) == 0
    out = capsys.readouterr().out
    assert "RSA key loaded" in out and "FAIL" not in out
    monkeypatch.setattr(localsettings, "load", lambda: {})
    assert cli.main(["doctor", "--realm", "qa2", "--offline"], env={}) == 1
