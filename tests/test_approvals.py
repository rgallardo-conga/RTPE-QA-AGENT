"""The user's approval before every use of company-p, global-platform-qe and smoke-test (user decision 2026-11-28),
enforced on every live path (coordinator 2026-12-02): the gate rtpe_qa.auth.authorize stands before every token request
and before the key reaches an external runner, live commands stop at it right after resolving their target, dry runs
plan and say that the approval is needed, and no default picks such an account."""

from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rtpe_qa import cli, executors, legacy
from rtpe_qa import report as report_mod
from rtpe_qa.auth import TOKEN_PATH, TokenProvider
from rtpe_qa.http import Http
from rtpe_qa.target import resolve_target
from rtpe_qa.tools import session as sessions
from rtpe_qa.tools import tenancy

TAG = "QA202612021800ABCD"


@pytest.fixture(autouse=True)
def isolated_runs(tmp_path, monkeypatch):
    """Sessions, reports and external-runner outputs of these tests stay under tmp_path."""
    monkeypatch.setattr(sessions, "runs_dir", lambda: tmp_path / "runs")
    monkeypatch.setattr(sessions, "locks_dir", lambda: tmp_path / "locks")
    monkeypatch.setattr(report_mod, "runs_dir", lambda: tmp_path / "runs")


@pytest.fixture()
def key_path(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "privatekey.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    return str(path)


def _recording_http() -> Http:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        return httpx.Response(200, json={})

    return Http(dry_run=False, transport=httpx.MockTransport(handler))


def test_no_token_without_an_approval_that_covers_the_account_realm_and_use(key_path, approvals):
    companyp = resolve_target("qa2", suite="health", service_account="company-p", env={})
    http = _recording_http()
    tokens = TokenProvider(companyp, http, dry_run=False, key_path=key_path)
    with pytest.raises(tenancy.PolicyError, match="company-p needs the user's approval before every use"):
        tokens.token("lookup")  # no approval in effect at all
    with tenancy.live_use("sweep"), pytest.raises(tenancy.PolicyError, match="nothing is sent for sweep"):
        tokens.token("lookup")
    approvals("who", {"company-p": ["staging"]}, commands=["whoami"])
    with tenancy.live_use("sweep", "who"), pytest.raises(tenancy.PolicyError, match="does not cover sweep"):
        tokens.token("lookup")
    approvals("qa1-only", {"company-p": ["qa1s1"]}, commands=["sweep"])
    with tenancy.live_use("sweep", "qa1-only"), pytest.raises(tenancy.PolicyError, match="does not cover company-p in staging"):
        tokens.token("lookup")
    assert http.calls == []  # every refusal came before any request, the token request included
    approvals("sweep-cp", {"company-p": ["staging"]}, commands=["sweep", "recipe:companyp-smoke"])
    with tenancy.live_use("sweep", "sweep-cp"):
        assert tokens.token("lookup")
    assert [c.url for c in http.calls] == [f"{companyp.auth_url}{TOKEN_PATH}"]
    with tenancy.live_use("recipe:lifecycle-lookup-tables", "sweep-cp"), pytest.raises(tenancy.PolicyError, match="does not cover"):
        tokens.token("lookup")  # a cached token is not handed out under another use either
    # accounts that need no approval are never asked for one
    default = resolve_target("qa2", suite="health", env={})
    assert TokenProvider(default, http, dry_run=False, key_path=key_path).token("lookup")


def test_the_key_reaches_no_external_runner_without_the_approval(monkeypatch, tmp_path, approvals):
    def started(*args, **kwargs):
        raise AssertionError("refused before any external runner starts")

    for module in (executors, legacy):
        monkeypatch.setattr(module.subprocess, "run", started)
        monkeypatch.setattr(module.shutil, "which", lambda exe: exe)
    env = {"PRIVATE_KEY_PATH": str(tmp_path / "privatekey.pem")}
    smoke = resolve_target("qa2", suite="health", service_account="smoke-test", env={})
    plan = executors.k6_suite_plan(smoke, "health", live=True, out_id=TAG)
    assert plan.account == "smoke-test"
    with pytest.raises(tenancy.PolicyError, match="smoke-test needs the user's approval"):
        executors.run(plan, env)
    step = executors.ExecPlan("k6-legacy", str(tmp_path), ["k6", "run", "x.js"], {}, {"TOKEN": "lookup access token"},
                              False, str(tmp_path), label="x.js", realm="staging", account="smoke-test")
    tokens_only = legacy.LegacyPlan(smoke, TAG, False, [step], [])
    with pytest.raises(tenancy.PolicyError, match="smoke-test needs the user's approval"):
        legacy.run(tokens_only, env, token_for=started)
    # an external suite's own DRY_RUN rehearsal with an approval never uses up a one-time approval
    approvals("once-k6", {"smoke-test": ["staging"]}, commands=["k6-suite"], once=True)
    rehearsal = executors.k6_suite_plan(smoke, "health", live=False, out_id=TAG)
    with tenancy.live_use("k6-suite", "once-k6"), pytest.raises(AssertionError, match="external runner"):
        executors.run(rehearsal, env)  # past the gate: the (patched) runner starts
    assert tenancy.consumed_by(tenancy.approvals()["once-k6"]) is None


def test_live_commands_stop_at_the_gate_and_dry_runs_say_the_approval_is_needed(monkeypatch, capsys, key_path, approvals):
    def sent(*args, **kwargs):
        raise AssertionError("a refused command sends nothing")

    monkeypatch.setattr(httpx.Client, "send", sent)
    env = {"PRIVATE_KEY_PATH": key_path}
    commands = [
        ["sweep", "--realm", "qa2", "--service-account", "company-p"],
        ["recipe", "run", "companyp-smoke", "--realm", "qa2", "--service-account", "company-p"],
        ["security", "--realm", "qa2", "--service-account", "smoke-test"],
        ["load", "--realm", "qa2", "--service-account", "company-p", "--service", "lookup", "--dataset", "companyp-default",
         "--profile", "sanity"],
        ["whoami", "--realm", "qa1", "--service-account", "company-p"],
        ["leftovers", "--realm", "qa2", "--service-account", "smoke-test", "--run-tag", TAG],
        ["health", "--realm", "qa2", "--service-account", "smoke-test"],
        ["call", "--realm", "qa2", "--service-account", "company-p", "lookup", "getAllIdAndNames"],
        ["eval-smoke", "--realm", "qa2", "--service-account", "global-platform-qe"],
        ["k6-suite", "health", "--realm", "qa2", "--service-account", "smoke-test"],
    ]
    for argv in commands:
        assert cli.main(argv + ["--live"], env=env) == 2, argv
        err = capsys.readouterr().err
        assert "needs the user's approval before every use" in err and "nothing is sent for" in err, argv
    assert cli.main(commands[0], env={}) == 0  # a dry run plans it and says why a live run would be refused
    out = capsys.readouterr().out
    assert "approval         : NEEDED, a live run is refused: company-p needs the user's approval" in out
    assert "DRY_RUN: nothing was sent" in out
    approvals("cp-whoami", {"company-p": ["staging"]}, commands=["whoami"])
    assert cli.main(commands[0] + ["--approval", "cp-whoami", "--live"], env=env) == 2
    assert "Approval cp-whoami does not cover sweep for company-p" in capsys.readouterr().err
    approvals("cp-sweep", {"company-p": ["staging"]}, commands=["sweep"])
    assert cli.main(commands[0] + ["--approval", "cp-sweep"], env={}) == 0
    assert "approval         : cp-sweep covers company-p in staging for sweep" in capsys.readouterr().out
    assert cli.command_use(cli.build_parser().parse_args(commands[1])) == "recipe:companyp-smoke"
    assert cli.command_use(cli.build_parser().parse_args(["security", "--realm", "qa2", "--operations"])) == "security:operations"


def test_a_one_time_approval_is_used_up_by_the_first_live_run(approvals):
    once = approvals("once-cli", {"company-p": ["staging"]}, commands=["sweep"], once=True)
    assert tenancy.approval_problem("company-p", "staging", tenancy.Grant("sweep", once)) is None  # a dry check uses nothing
    assert tenancy.consumed_by(tenancy.approvals()[once]) is None
    with tenancy.live_use("sweep", once) as grant:
        tenancy.note_run(TAG)
        assert tenancy.check_live_use("company-p", "staging", grant)["id"] == once
        assert tenancy.consumed_by(tenancy.approvals()[once]) == TAG
        tenancy.check_live_use("company-p", "staging", grant)  # the same run keeps using it
    with tenancy.live_use("sweep", once) as other, pytest.raises(tenancy.PolicyError, match=f"session {TAG} consumed it"):
        tenancy.check_live_use("company-p", "staging", other)
    with tenancy.live_use("leftovers", once, consumer=TAG) as check:  # the read-only leftover check of that same run
        tenancy.check_live_use("company-p", "staging", check)
    closed = approvals("closed-cli", {"company-p": ["staging"]}, commands=["sweep"], closed="2026-12-02")
    with tenancy.live_use("sweep", closed) as grant, pytest.raises(tenancy.PolicyError, match="closed-cli is closed"):
        tenancy.check_live_use("company-p", "staging", grant)  # kept as history: it covers no live use


def test_a_session_tool_needs_the_sessions_approval_at_the_gate_too(monkeypatch, key_path, approvals):
    from rtpe_qa.tools import runner

    approvals("cp-session", {"company-p": ["staging"]}, tools=["whoami"])
    s = sessions.Session.open("qa2", service_account="company-p", approval="cp-session", live=True, env={})
    env = {"PRIVATE_KEY_PATH": key_path}
    http = _recording_http()
    assert runner.execute("whoami", {}, session=s, live=True, env=env, http=http).status in ("ok", "fail")
    assert any(c.url.endswith(TOKEN_PATH) for c in http.calls)  # the session's approval covered the tool at the gate
    monkeypatch.setattr(tenancy, "_approvals_raw", lambda: {"approvals": []})  # the approval is withdrawn afterwards
    later = _recording_http()
    refused = runner.execute("whoami", {}, session=s, live=True, env=env, http=later)
    assert refused.status == "refused" and "No approval 'cp-session'" in refused.error and later.calls == []
