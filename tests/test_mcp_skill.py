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
