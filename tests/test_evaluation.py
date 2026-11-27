import json
from datetime import date

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rtpe_qa import cli
from rtpe_qa.auth import TokenProvider
from rtpe_qa.components import evaluation
from rtpe_qa.http import Http
from rtpe_qa.target import GuardError, resolve_target


@pytest.fixture()
def key_path(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "privatekey.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(path)


def test_expected_value_matches_k6_math():
    assert evaluation.current_currency(57) == 57
    assert evaluation.current_currency(1200) == 100
    assert evaluation.current_currency(1234) == 34
    assert evaluation.expected_value(1234, 3, None) == 3702
    assert evaluation.expected_value(1234, 3, 17) == pytest.approx(3702 * 34 / 17)


def test_payload_and_url():
    target = resolve_target("qa2", suite="smoke", env={})
    assert evaluation.build_payload([7])["batchItems"][0]["key"][4] == {"dimName": "DIM5", "nodeName": 7}
    url = evaluation.build_url(target, 3, version="v2", currency=12, on=date(2026, 11, 19))
    assert url == "https://evaluation-pps.staging.proscloud.com/api/method/name/PM3/values/batch/v2?on=2026-11-19&cur=CUR12"
    assert evaluation.pick_nodes(5, 9) == evaluation.pick_nodes(5, 9)


def _eval_server(break_pm=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        assert request.method == "POST"
        pm = int(request.url.path.split("/PM")[1].split("/")[0])
        cur = request.url.params.get("cur")
        target = int(cur[3:]) if cur else None
        items = json.loads(request.content)["batchItems"]
        out = []
        for item in items:
            node = item["key"][0]["nodeName"]
            value = evaluation.expected_value(node, pm, target) + (5 if pm == break_pm else 0)
            out.append({"elements": [{"name": "x", "value": 0}, {"name": "final", "value": value}]})
        return httpx.Response(200, json={"itemResults": out})

    return Http(dry_run=False, transport=httpx.MockTransport(handler))


def test_smoke_all_pass_and_detects_wrong_values(key_path):
    target = resolve_target("qa1", suite="smoke", env={})
    http = _eval_server()
    results = evaluation.smoke(target, http, TokenProvider(target, http, dry_run=False, key_path=key_path), pms=[1, 2, 3, 4, 5], currency=17)
    assert all(r.ok for r in results) and "5/5 pricing methods passed" in evaluation.summarize(results)
    http = _eval_server(break_pm=4)
    results = evaluation.smoke(target, http, TokenProvider(target, http, dry_run=False, key_path=key_path), pms=[3, 4])
    text = evaluation.summarize(results)
    assert "PM4  0/10 items correct" in text and "expected" in text and "1/2 pricing methods passed" in text


def test_pm_above_5_and_accounts_without_dataset1_are_refused(key_path):
    target = resolve_target("qa2", suite="smoke", env={})
    http = _eval_server()
    tokens = TokenProvider(target, http, dry_run=False, key_path=key_path)
    with pytest.raises(GuardError, match="only up to PM5"):
        evaluation.evaluate(target, http, tokens, 6, [1])
    smoke_account = resolve_target("qa2", suite="smoke", service_account="smoke-test", env={})
    with pytest.raises(GuardError, match="does not hold dataset1"):
        evaluation.max_pricing_method(smoke_account)


def test_cli_eval_smoke_dry_run(capsys):
    assert cli.main(["eval-smoke", "--realm", "qa2"], env={}) == 0
    out = capsys.readouterr().out
    assert "DRY_RUN: nothing was sent. 5 POST requests planned" in out and "/PM5/values/batch" in out
    assert cli.main(["eval-smoke", "--realm", "qa2", "--pm", "6"], env={}) == 2
    capsys.readouterr()
    assert cli.main(["eval-smoke", "--realm", "qa2", "--service-account", "global-platform-qe"], env={}) == 0
    assert "global-platform-qe (50c19770-ed01-4451-8b21-c480d279f6e1)" in capsys.readouterr().out
    assert cli.main(["eval-smoke", "--realm", "qa2", "--service-account", "smoke-test"], env={}) == 2  # no dataset1
    assert "Valid: control-developers, global-platform-qe" in capsys.readouterr().err
