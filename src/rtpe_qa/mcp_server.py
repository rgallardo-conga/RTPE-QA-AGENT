"""MCP server (stdio) over the tool registry: `rtpe-qa mcp`.

It exposes, to any MCP client (Copilot app/CLI, VS Code, Claude Code):
- session_open, session_status, session_list, session_close: test sessions and their ledger;
- plan_prerequisites, tools_describe: the dependency resolver and the catalog of tools;
- run_sweep, run_security, run_load, run_compare, run_route_check, run_quiet_check, run_leftovers, run_verified: the CLI
  scenario commands (rtpe_qa.mcp_commands: a child process of the real CLI, same guards; load only sanity/short/baseline);
- every tool of rtpe_qa.tools (create_dimension, add_nodes, ..., evaluate_price_items, delete_currency, ...), with its JSON
  schema plus `session` (required) and `live` (default false: a dry run that returns the exact requests).

Every call goes through rtpe_qa.tools.runner, so the guards and the tenant policy are exactly those of the CLI: dry run by
default, writes only on run-tagged objects, deletes only of objects the session ledger proves, approvals for the shared
tenants, tenant-wide only on the EC accounts. stdout is the protocol transport: nothing else is ever printed there.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from . import catalog

SESSION_TOOLS = {
    "session_open": {
        "description": "Open a test session (run tag, target, ledger). Shows realm, tenant, environment and account. Accounts "
                       "that need the user's approval before every use (global-platform-qe, company-p, smoke-test) need an "
                       "approval id of catalog/approvals.yaml. live=true opens a live session (its tools may send).",
        "schema": {"type": "object", "properties": {
            "realm": {"type": "string", "enum": ["qa1", "qa2"], "description": "qa1 (qa1s1, congacloud) or qa2 (staging, proscloud)"},
            "service_account": {"type": "string", "description": "default control-developers; EC pool (qa2): rtpe-ec, rtpe-ec2, rtpe-ec3"},
            "approval": {"type": "string", "description": "approval id (catalog/approvals.yaml) for accounts that ask before every use"},
            "purpose": {"type": "string", "description": "what the session tests"},
            "live": {"type": "boolean", "default": False}}, "required": ["realm"], "additionalProperties": False}},
    "session_status": {
        "description": "Objects the session created, pending cleanups (in close order), tools run and metrics.",
        "schema": {"type": "object", "properties": {"session": {"type": "string"}}, "required": ["session"], "additionalProperties": False}},
    "session_list": {
        "description": "Sessions under runs/ (open only by default).",
        "schema": {"type": "object", "properties": {"all": {"type": "boolean", "default": False}}, "additionalProperties": False}},
    "session_close": {
        "description": "Close a session: cleanups in reverse creation order (each delete sent once), read-only leftover check "
                       "(must be 0), report.json, report.md and metrics.csv under runs/<tag>/. live=false plans it only.",
        "schema": {"type": "object", "properties": {"session": {"type": "string"}, "live": {"type": "boolean", "default": False}},
                   "required": ["session"], "additionalProperties": False}},
    "plan_prerequisites": {
        "description": "The ordered tool chain (with suggested parameters) that makes a goal runnable: a tool name or an object "
                       "kind (dimension, nodes, lookup_table, records, currency, conversion, pricing_method...). mode=write: "
                       "run-tagged mini fixture; mode=read: the account's cataloged dataset (read-only).",
        "schema": {"type": "object", "properties": {
            "goal": {"type": "string"}, "mode": {"type": "string", "enum": ["write", "read"], "default": "write"},
            "session": {"type": "string", "description": "use the session's account (dataset, currency policy)"},
            "dataset": {"type": "string"}}, "required": ["goal"], "additionalProperties": False}},
    "tools_describe": {
        "description": "Parameters, dependencies (requires/produces), cleanup and operations of one tool, or the list of all.",
        "schema": {"type": "object", "properties": {"name": {"type": "string"}}, "additionalProperties": False}},
}


def _env() -> dict[str, str]:
    from .localsettings import environment

    return environment(os.environ)


def tool_list() -> list[dict[str, Any]]:
    """[{name, description, inputSchema, annotations}] for every exposed tool (also used by the tests)."""
    from .tools import registry

    out = [{"name": name, "description": meta["description"], "inputSchema": meta["schema"],
            "annotations": {"read_only_hint": name in ("session_status", "session_list", "plan_prerequisites", "tools_describe")}}
           for name, meta in SESSION_TOOLS.items()]
    from . import mcp_commands

    out += mcp_commands.tool_defs()
    for spec in registry.tools().values():
        schema = spec.input_schema()
        schema = {**schema, "properties": {**schema["properties"],
                                           "session": {"type": "string", "description": "session tag (session_open)"},
                                           "live": {"type": "boolean", "default": False,
                                                    "description": "send for real (a live session); false = dry run"}},
                  "required": ["session", *schema["required"]]}
        flags = f"[{spec.service}, {spec.side_effect}" + (", EC accounts in qa2 only" if spec.ec_only else "") + "]"
        deps = (f" Requires: {', '.join(spec.requires)}." if spec.requires else "") + \
               (f" Cleanup: {spec.cleanup}." if spec.cleanup else "")
        out.append({"name": spec.name, "description": f"{spec.summary} {flags}.{deps} Dry run unless live=true.",
                    "inputSchema": schema,
                    "annotations": {"read_only_hint": spec.side_effect == "read",
                                    "destructive_hint": spec.name.startswith("delete_") or spec.side_effect == "tenant-wide"}})
    return out


def dispatch(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """(JSON result, is_error) of one call. Refusals and failures are results, not exceptions."""
    from .protected import ProtectedDataError
    from .target import GuardError
    from .tools import deps, registry, runner, session as sessions
    from .tools.core import ToolError

    env = _env()
    args = dict(args or {})
    try:
        if name == "session_open":
            alias = args.pop("realm")
            s = sessions.Session.open(alias, service_account=args.get("service_account"), approval=args.get("approval"),
                                      purpose=args.get("purpose", ""), live=bool(args.get("live")), env=env)
            return {"session": s.tag, "live": s.live, "where": s.where(), "serving": s.meta.get("serving"), "policy": s.meta["policy"],
                    "approval": s.meta.get("approval"), "ledger": f"runs/{s.tag}/ledger.jsonl"}, False
        if name == "session_status":
            return sessions.Session.load(args["session"]).status(), False
        if name == "session_list":
            return {"sessions": sessions.list_sessions(None if args.get("all") else "open")}, False
        if name == "session_close":
            s = sessions.Session.load(args["session"])
            rep = runner.close(s, live=bool(args.get("live")), env=env)
            return rep, bool(args.get("live")) and rep.get("result") != "pass"
        if name == "plan_prerequisites":
            from .cli_tools import plan_for

            return plan_for(args["goal"], mode=args.get("mode", "write"), session_tag=args.get("session"),
                            dataset=args.get("dataset")), False
        if name == "tools_describe":
            if args.get("name"):
                spec = registry.get(args["name"])
                return {"name": spec.name, "describe": spec.describe(), "inputSchema": spec.input_schema()}, False
            return {"tools": [{"name": t.name, "service": t.service, "side_effect": t.side_effect, "summary": t.summary}
                              for t in registry.tools().values()]}, False
        from . import mcp_commands

        if name in mcp_commands.COMMANDS:
            return mcp_commands.run(name, args)
        if name in registry.tools():
            tag = args.pop("session", None)
            live = bool(args.pop("live", False))
            if not tag:
                return {"error": "session is required: open one with session_open"}, True
            result = runner.execute(name, args, session=sessions.Session.load(tag), live=live, env=env)
            return result.as_dict(), result.status in ("fail", "refused")
        return {"error": f"unknown tool {name!r}"}, True
    except (GuardError, ProtectedDataError, ToolError, KeyError) as exc:
        return {"status": "refused", "error": str(exc)}, True


def main() -> int:
    import anyio
    import mcp_types as types
    from mcp.server.lowlevel.server import Server
    from mcp.server.stdio import stdio_server

    from .cli import _use_os_trust_store

    _use_os_trust_store()

    async def on_list_tools(ctx: Any, params: Any) -> Any:
        tools = []
        for t in tool_list():
            ann = t["annotations"]
            tools.append(types.Tool(name=t["name"], description=t["description"], input_schema=t["inputSchema"],
                                    annotations=types.ToolAnnotations(read_only_hint=ann.get("read_only_hint"),
                                                                      destructive_hint=ann.get("destructive_hint"))))
        return types.ListToolsResult(tools=tools)

    async def on_call_tool(ctx: Any, params: Any) -> Any:
        data, is_error = await anyio.to_thread.run_sync(dispatch, params.name, dict(params.arguments or {}))
        text = json.dumps(data, indent=1, default=str)
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=is_error)

    server = Server("rtpe-qa", version="0.2.0", instructions=(
        "RTPE QA tools. Open a session first (session_open, dry run by default), plan with plan_prerequisites, run tools "
        "(dry run unless live=true in a live session), then session_close. Skill: .claude/skills/rtpe-qa/SKILL.md in "
        f"{catalog.root()}."), on_list_tools=on_list_tools, on_call_tool=on_call_tool)

    async def serve() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    print(f"rtpe-qa MCP server (stdio), repo {catalog.root()}", file=sys.stderr)
    anyio.run(serve)
    return 0
