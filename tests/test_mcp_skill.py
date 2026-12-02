"""Chat front-ends of the tools: the MCP server (same registry, same guards) and the generated skill references."""

import pytest

from rtpe_qa import report as report_mod
from rtpe_qa.tools import registry, session as sessions


@pytest.fixture(autouse=True)
def isolated_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "runs_dir", lambda: tmp_path / "runs")
    monkeypatch.setattr(sessions, "locks_dir", lambda: tmp_path / "locks")
    monkeypatch.setattr(report_mod, "runs_dir", lambda: tmp_path / "runs")


def test_mcp_exposes_every_tool_with_session_and_live_and_the_same_guards():
    from rtpe_qa import mcp_server

    exposed = {t["name"]: t for t in mcp_server.tool_list()}
    assert set(registry.tools()) <= set(exposed)
    assert {"session_open", "session_status", "session_list", "session_close", "plan_prerequisites"} <= set(exposed)
    for name in registry.tools():
        schema = exposed[name]["inputSchema"]
        assert "session" in schema["required"] and schema["properties"]["live"]["default"] is False
    assert exposed["delete_dimension"]["annotations"]["destructive_hint"]
    data, is_error = mcp_server.dispatch("create_dimension", {"levels": ["L1"]})
    assert is_error and "session is required" in data["error"]
    opened, _ = mcp_server.dispatch("session_open", {"realm": "qa2"})
    refused, is_error = mcp_server.dispatch("delete_dimension", {"session": opened["session"], "name": "DIM1"})
    assert is_error and refused["status"] == "refused" and "not in the ledger" in refused["error"]
    planned, is_error = mcp_server.dispatch("create_dimension", {"session": opened["session"]})
    assert not is_error and planned["status"] == "planned" and not planned["live"]


def test_skill_references_are_generated_from_code():
    from rtpe_qa import skill

    assert skill.generate(check=True) == [], "run: rtpe-qa skill generate"
    assert (skill.skill_dir() / "SKILL.md").is_file()


def test_mcp_cli_wrappers_keep_the_cli_guards():
    from rtpe_qa import mcp_commands, mcp_server

    exposed = {t["name"]: t for t in mcp_server.tool_list()}
    assert set(mcp_commands.COMMANDS) <= set(exposed) and not set(mcp_commands.COMMANDS) & set(registry.tools())
    # dry run by default: no --live unless asked; the CLI's own approval, long-run and window guards stay in force
    assert "--live" not in mcp_commands.build_argv("run_load", {"realm": "qa2", "profile": "short", "service": "lookup"})
    argv = mcp_commands.build_argv("run_load", {"realm": "qa2", "profile": "baseline", "service": "lookup", "live": True,
                                                "duration": "4m", "approval": "x"})
    assert argv[0] == "load" and "--live" in argv and ["--approval", "x"] == argv[argv.index("--approval"):][:2]
    # long profiles, escape hatches, preview and prod are not reachable
    for bad in ({"realm": "qa2", "profile": "soak"}, {"realm": "qa2", "profile": "spike"}, {"realm": "us1", "profile": "short"},
                {"realm": "qa2", "profile": "short", "allow_long": True}, {"realm": "qa2", "profile": "short", "prom_rw": True}):
        data, is_error = mcp_server.dispatch("run_load", bad)
        assert is_error and data["status"] == "refused"
    assert mcp_server.dispatch("run_sweep", {"realm": "preview"})[1]
    assert mcp_server.dispatch("run_quiet_check", {"live": True})[1]  # read-only commands take no live flag
    assert mcp_commands.build_argv("run_verified", {"testids": ["QA1", "QA2"]}) == ["verified", "--record", "QA1", "QA2"]


def test_mcp_cli_wrapper_dry_run_runs_the_real_cli_without_sending():
    from rtpe_qa import mcp_server

    data, is_error = mcp_server.dispatch("run_load", {"realm": "qa2", "profile": "short", "service": "lookup"})
    assert not is_error and data["exit_code"] == 0 and not data["live"] and "DRY_RUN" in data["output"]
    # an account that asks before every use: the dry run says so (the live gate is covered by tests/test_approvals.py)
    asked, is_error = mcp_server.dispatch("run_sweep", {"realm": "qa2", "service_account": "smoke-test"})
    assert not is_error and "NEEDED" in asked["output"] and "DRY_RUN" in asked["output"]
