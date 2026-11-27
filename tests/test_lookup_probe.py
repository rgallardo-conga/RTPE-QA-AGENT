import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rtpe_qa import cli
from rtpe_qa.auth import TokenProvider
from rtpe_qa.components import lookup_probe
from rtpe_qa.http import Http
from rtpe_qa.target import resolve_target


@pytest.fixture()
def key_path(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "privatekey.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(path)


def test_expand_ranges():
    assert lookup_probe.expand("LOOKUP1..LOOKUP3") == ["LOOKUP1", "LOOKUP2", "LOOKUP3"]
    assert lookup_probe.expand("LOOKUP_0..LOOKUP_2") == ["LOOKUP_0", "LOOKUP_1", "LOOKUP_2"]
    assert lookup_probe.expand("Lookup-1..Lookup-2") == ["Lookup-1", "Lookup-2"]
    assert lookup_probe.expand("Single") == ["Single"]


def test_plan_is_get_only_and_uses_the_account_datasets():
    target = resolve_target("qa2", suite="health", env={})  # control-developers: dataset1 + dataset2 lookups
    plan = lookup_probe.build_plan(target)
    assert len(plan) == 8 + 5 + 50  # dataset1 is used only up to LOOKUP5
    assert plan[0][1] == "https://lookup-pps.staging.proscloud.com/api/table"
    assert {"pros-hvs-consistency": "LOWEST", "pros-rtpe-cache": "disable.metadata"} in [h for _, _, h in plan]
    assert plan[-1][1].endswith("/api/table/name/LOOKUP_49")
    smoke = resolve_target("qa2", suite="health", service_account="smoke-test", env={})
    assert len(lookup_probe.build_plan(smoke)) == 8  # no datasets, only the list variations


def test_live_probe_finds_the_broken_table(key_path):
    target = resolve_target("qa1", suite="health", env={})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        assert request.method == "GET"
        if request.url.path == "/api/table":
            ok = request.headers.get("pros-hvs-consistency") == "LOWEST"
            return httpx.Response(200 if ok else 500, json=[] if ok else {"code": 500, "message": "logged (ID abc)"})
        if request.url.path.endswith("/LOOKUP_7"):
            return httpx.Response(500, json={"code": 500, "message": "logged (ID def)"})
        if request.url.path.endswith("/LOOKUP_49"):
            return httpx.Response(404, json={"code": 404})
        return httpx.Response(200, json={"id": "x", "name": "n"})

    http = Http(dry_run=False, transport=httpx.MockTransport(handler))
    results = lookup_probe.run(target, http, TokenProvider(target, http, dry_run=False, key_path=key_path))
    text = lookup_probe.summarize(results)
    assert "HTTP 200" in text and "consistency=LOWEST" in text
    assert "HTTP 500: 1  LOOKUP_7" in text and "HTTP 404: 1  LOOKUP_49" in text and "ID def" in text


def test_follow_methods_finds_broken_table_ids(key_path):
    target = resolve_target("qa2", suite="health", env={})
    good, broken = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        assert request.method == "GET"
        if path.endswith("/method/name/PM_6"):
            return httpx.Response(200, json={"elements": [{"formula": 'LOOKUP("LOOKUP_6")', "tableId": broken}]})
        if path.startswith("/api/method/name/"):
            return httpx.Response(200, json={"elements": [{"formula": 'LOOKUP("LOOKUP1")', "tableId": good}]})
        if path.endswith(good):
            return httpx.Response(200, json={"id": good, "name": "LOOKUP1"})
        if path.endswith(broken):
            return httpx.Response(500, json={"code": 500, "message": "logged (ID zzz)"})
        return httpx.Response(404, json={"code": 404})

    http = Http(dry_run=False, transport=httpx.MockTransport(handler))
    methods, checks = lookup_probe.follow_methods(target, http, TokenProvider(target, http, dry_run=False, key_path=key_path))
    assert len(methods) == 15  # PM1..PM5 and PM_1..PM_10
    assert ("PM_6", 200, ["LOOKUP_6"]) in methods
    assert "PM6" not in [m[0] for m in methods]
    text = lookup_probe.summarize_methods(methods, checks)
    assert f"200  id {good} LOOKUP1" in text and f"500  id {broken}" in text and "ID zzz" in text


def test_cli_probe_dry_run(capsys):
    assert cli.main(["probe-lookup", "--realm", "qa2"], env={}) == 0
    out = capsys.readouterr().out
    assert "DRY_RUN: nothing was sent. 63 GET requests planned" in out
