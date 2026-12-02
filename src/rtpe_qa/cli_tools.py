"""CLI for the executable tools: tools list|describe|schema|validate, tool <name>, session open|status|list|close,
plan-prerequisites. Dry run is the default everywhere: a tool sends only in a live session with --live."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Mapping

from .target import GuardError

COMMANDS = ("tools", "tool", "session", "plan-prerequisites", "mcp", "skill", "ui")


def add_parsers(sub: Any) -> None:
    from .target import NAMESPACES

    tl = sub.add_parser("tools", help="the executable tools (small business actions): list, describe, JSON schema, validate")
    tsub = tl.add_subparsers(dest="tools_cmd", required=True)
    ls = tsub.add_parser("list", help="list the tools")
    ls.add_argument("--service")
    ds = tsub.add_parser("describe", help="parameters, dependencies, cleanup and operations of a tool")
    ds.add_argument("name")
    sc = tsub.add_parser("schema", help="JSON schema of the tools' parameters (what the MCP server exposes)")
    sc.add_argument("name", nargs="?")
    tsub.add_parser("validate", help="check the registry against the specs, the manifests and itself")

    tr = sub.add_parser("tool", help="run one tool inside a session (dry run unless --live in a live session)")
    tr.add_argument("name")
    tr.add_argument("--session", required=True, help="session tag (rtpe-qa session open)")
    tr.add_argument("--set", action="append", metavar="K=V", help="parameter (repeatable); arrays as a,b,c or JSON")
    tr.add_argument("--params", help="parameters as a JSON object")
    tr.add_argument("--params-file", help="parameters from a JSON file (PowerShell strips quotes from inline JSON)")
    tr.add_argument("--live", action="store_true", help="really send (the session must be live)")
    tr.add_argument("--json", action="store_true", help="print the full result as JSON")

    ss = sub.add_parser("session", help="test sessions: open, status, list, close (cleanup, leftovers, report)")
    ssub = ss.add_subparsers(dest="session_cmd", required=True)
    so = ssub.add_parser("open", help="open a session: run tag, target and ledger (policy checks first)")
    so.add_argument("--realm", required=True, help="qa1 or qa2")
    so.add_argument("--service-account", help="default: control-developers (catalog/service-accounts.yaml)")
    so.add_argument("--namespace", default="PODPPS", type=str.upper, choices=NAMESPACES)
    so.add_argument("--cloud", choices=("proscloud", "congacloud"))
    so.add_argument("--approval", help="approval id of catalog/approvals.yaml (accounts that need one before every use)")
    so.add_argument("--purpose", default="", help="what the session tests (goes into the report)")
    so.add_argument("--live", action="store_true", help="a live session: its tools may send with --live")
    so.add_argument("--json", action="store_true")
    st = ssub.add_parser("status", help="objects, pending cleanups, tools and metrics of a session")
    st.add_argument("tag")
    st.add_argument("--json", action="store_true")
    sl = ssub.add_parser("list", help="sessions under runs/")
    sl.add_argument("--open", action="store_true", help="only open sessions")
    sc2 = ssub.add_parser("close", help="clean up (reverse order), check leftovers (read-only) and write the report")
    sc2.add_argument("tag")
    sc2.add_argument("--live", action="store_true", help="really send the cleanups (a live session)")
    sc2.add_argument("--json", action="store_true")
    sr = ssub.add_parser("replay", help="run an earlier session's tool calls again in this session (its run tag replaced; "
                                        "dataset objects never used on another tenant)")
    sr.add_argument("source", help="tag of the earlier (live) session whose tool calls to replay")
    sr.add_argument("--session", required=True, help="the session to run them in (rtpe-qa session open)")
    sr.add_argument("--map", action="append", metavar="OLD=NEW", help="replace an exact parameter value (repeatable), "
                                                                       "e.g. a dataset currency used as a record value")
    sr.add_argument("--skip", action="append", metavar="TOOL", help="a tool not to replay (repeatable)")
    sr.add_argument("--only", action="append", metavar="TOOL", help="replay only these tools (repeatable)")
    sr.add_argument("--live", action="store_true", help="really send (the session must be live)")

    pp = sub.add_parser("plan-prerequisites", help="the ordered tool chain that makes a goal (tool or object kind) runnable")
    pp.add_argument("goal")
    pp.add_argument("--mode", choices=("write", "read"), default="write",
                    help="write: run-tagged mini fixture; read: reuse the account's cataloged dataset")
    pp.add_argument("--session", help="use the session's account (dataset, currency policy)")
    pp.add_argument("--dataset", help="dataset for --mode read (default: the session account's)")
    pp.add_argument("--json", action="store_true")

    sub.add_parser("mcp", help="MCP server (stdio) over the tools, for chat clients (Copilot, VS Code, Claude Code)")

    sk = sub.add_parser("skill", help="the rtpe-qa skill: generate its references, or install it for the user")
    sksub = sk.add_subparsers(dest="skill_cmd", required=True)
    sg = sksub.add_parser("generate", help="write .claude/skills/rtpe-qa/references/*.md from code and catalogs")
    sg.add_argument("--check", action="store_true", help="only report references that are out of date")
    si = sksub.add_parser("install", help="copy the skill to ~/.copilot/skills and ~/.claude/skills (the user runs it)")
    si.add_argument("--personal", action="store_true", required=True)
    si.add_argument("--yes", action="store_true", help="really copy (without it: show what would be copied)")

    ui = sub.add_parser("ui", help="Pronto UI browser suite (Edge, Python Playwright; extra: uv sync --extra ui)")
    uisub = ui.add_subparsers(dest="ui_cmd", required=True)
    ul = uisub.add_parser("login", help="open a headed Edge on the Lookup page; you sign in once (saved in .tmp/ui-auth)")
    ul.add_argument("--realm", required=True)
    ul.add_argument("--timeout", type=float, default=300.0, help="seconds to wait for the sign-in")
    us = uisub.add_parser("status", help="is there a saved sign-in, and how old (never its content)")
    us.add_argument("--realm", required=True)
    ur = uisub.add_parser("run", help="headless checks of the Lookup page with the saved sign-in (report under runs/)")
    ur.add_argument("--realm", required=True)
    ur.add_argument("--expect-table", action="append", help="a table name that must be shown on the page (repeatable)")
    ur.add_argument("--headed", action="store_true", help="show the browser")
    ur.add_argument("--namespace", default="PODPPS", type=str.upper, choices=NAMESPACES, help="ignored: the UI host has no -pps")
    ur.add_argument("--service-account", help="the account whose tenant the signed-in user works in (known failures)")
    ur.add_argument("--cloud", choices=("proscloud", "congacloud"))
    ur.add_argument("--live", action="store_true", help="really open the page (default: show what would be checked)")


def _params(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if args.params_file:
        out.update(json.loads(Path(args.params_file).read_text(encoding="utf-8")))
    if args.params:
        try:
            out.update(json.loads(args.params))
        except ValueError as exc:
            raise GuardError(f"--params is not valid JSON ({exc}); PowerShell strips double quotes: use --params-file or --set.") from exc
    for pair in args.set or []:
        if "=" not in pair:
            raise GuardError(f"--set expects K=V, got {pair!r}.")
        key, value = pair.split("=", 1)
        out[key] = value
    return out


def run(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    from .localsettings import environment

    env = environment(env)
    if args.cmd == "mcp":
        from . import mcp_server

        return mcp_server.main()
    if args.cmd == "skill":
        from . import skill

        if args.skill_cmd == "generate":
            differ = skill.generate(check=args.check)
            if args.check:
                print("\n".join(differ) + "\nRun `rtpe-qa skill generate`." if differ else "Skill references are up to date.")
                return 1 if differ else 0
            print("\n".join(f"written: {d}" for d in differ) if differ else "Skill references were already up to date.")
            return 0
        for line in skill.install_personal(yes=args.yes):
            print(line)
        print("\n" + skill.install_text())
        if not args.yes:
            print("\nNothing was copied. The user runs it with --yes (user decision 2026-11-28: the agent never writes "
                  "outside the repo).")
        return 0
    if args.cmd == "tools":
        return _tools(args)
    if args.cmd == "tool":
        return _tool(args, env)
    if args.cmd == "session":
        return _session(args, env)
    if args.cmd == "plan-prerequisites":
        return _plan(args)
    if args.cmd == "ui":
        return _ui(args, env)
    raise GuardError(f"Unknown command {args.cmd}")


def _ui(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    from . import ui
    from .protected import new_run_tag
    from .report import runs_dir

    if args.ui_cmd == "status":
        print(json.dumps(ui.status(_realm(args.realm)), indent=2))
        return 0
    if args.ui_cmd == "login":
        out = ui.login(args.realm, timeout_s=args.timeout, env=dict(env))
        print(json.dumps(out, indent=2))
        return 0 if out.get("signed_in") else 1
    tag = new_run_tag()
    if not args.live:
        from .target import resolve_target

        target = resolve_target(args.realm, suite="health", service_account=args.service_account, cloud=args.cloud, env=dict(env))
        state = ui.status(target.realm)
        print(f"page        : {ui.base_url(target)}{ui.PAGE} (Edge, headless{'; headed' if args.headed else ''})")
        print(f"signed in   : {'yes, ' + str(state.get('age_hours')) + ' h old' if state['signed_in'] else 'no: run rtpe-qa ui login --realm ' + args.realm}")
        print("checks      : page stays on the app, /api/version, /api/menus has 'lookups', /api/gateway/lookup (known 5xx of "
              "the tenant reported as known), console errors" + (f", tables {', '.join(args.expect_table)}" if args.expect_table else ""))
        print(f"outputs     : runs/{tag}/ui (report.json, screenshot)\n\nDRY_RUN: nothing was opened. Re-run with --live.")
        return 0
    result = ui.run(args.realm, out_dir=runs_dir() / tag / "ui", expect_tables=args.expect_table, headed=args.headed,
                    env=dict(env), service_account=args.service_account, cloud=args.cloud)
    for c in result.checks:
        mark = "ok  " if c["ok"] else "FAIL"
        print(f"  {mark} {c['check']:<28} {c['detail']}" + (f" (known: {c['known']})" if c.get("known") else ""))
    print(f"\nmetrics: {json.dumps({k: v for k, v in result.metrics.items() if k != 'slowest_api'})}")
    print(f"slowest API calls: {json.dumps(result.metrics.get('slowest_api'))}")
    for note in result.notes:
        print(f"note: {note}")
    print(f"\n{'PASS' if result.passed else 'FAIL'}  report: runs/{tag}/ui/report.json, screenshots: {', '.join(result.screenshots)}")
    return 0 if result.passed else 1


def _realm(name: str) -> str:
    from . import catalog

    return (catalog.load("realms").get("aliases") or {}).get(name, name)


def _tools(args: argparse.Namespace) -> int:
    from .tools import registry

    if args.tools_cmd == "list":
        for t in registry.by_service(args.service):
            flags = t.side_effect + (", EC" if t.ec_only else "")
            print(f"{t.name:<26} {t.service:<11} {flags:<18} {t.summary[:96]}")
        print(f"\n{len(registry.by_service(args.service))} tools. `rtpe-qa tools describe <name>` for parameters.")
        return 0
    if args.tools_cmd == "describe":
        print(registry.get(args.name).describe())
        return 0
    if args.tools_cmd == "schema":
        specs = [registry.get(args.name)] if args.name else list(registry.tools().values())
        print(json.dumps({t.name: {"description": t.summary, "inputSchema": t.input_schema()} for t in specs}, indent=2))
        return 0
    problems = registry.validate()
    print("\n".join(problems) if problems else f"{len(registry.tools())} tools are valid.")
    return 1 if problems else 0


def format_result(r: dict[str, Any]) -> str:
    w = r.get("where") or {}
    head = f"{r['tool']}: {r['status'].upper()}  (session {r['session']}, {'live' if r['live'] else 'dry run'}; " \
           f"{w.get('realm')} / {w.get('account')} / tenant {w.get('tenant_id')})"
    lines = [head]
    if r.get("error"):
        lines.append(f"  error    : {r['error']}")
    for c in r.get("created") or []:
        lines.append(f"  created  : {c['kind']} {c['name']}" + (f" ({c['id']})" if c.get("id") else "")
                     + (f" [{c['count']} names]" if c.get("count") else ""))
    for d in r.get("deleted") or []:
        lines.append(f"  deleted  : {d['kind']} {d['name']} -> {d['status']} (gone: {d['gone']})")
    for k, v in (r.get("outputs") or {}).items():
        lines.append(f"  output   : {k} = {json.dumps(v, default=str)[:300]}")
    for c in r.get("checks") or []:
        lines.append(f"  check    : {'ok  ' if c['ok'] else 'FAIL'} {c['check']}  {c.get('detail', '')[:200]}")
    for q in r.get("requests") or []:
        lines.append(f"  plan     : {q['label']}: {q['request']}" + (f"  until {q['until']}" if q.get("until") else "")
                     + ("  [sent once]" if q.get("once") else ""))
    m = r.get("metrics") or {}
    if r["live"] and m.get("calls"):
        lines.append(f"  metrics  : {m['calls']} calls, {m['retries']} retries, {m['readiness_reads']} readiness reads, "
                     f"error rate {m['error_rate']:.1%}; wall {m.get('wall_ms')} ms = service {m.get('service_ms')} + auth "
                     f"{m.get('auth_ms')} + wait {m.get('wait_ms')} + local {m.get('local_ms')}"
                     + (f"; time to consistency {m['time_to_consistency_ms']}" if m.get("time_to_consistency_ms") else ""))
        for op, s in (m.get("operations") or {}).items():
            lines.append(f"             {op:<44} n={s['n']:<3} p50={s['p50']} p95={s['p95']} max={s['max']} ms")
    ev = r.get("evidence") or {}
    if ev.get("error_ids") or ev.get("request_ids"):
        lines.append(f"  evidence : error ids {ev.get('error_ids')}, request ids {ev.get('request_ids')[:10]}")
    for n in r.get("notes") or []:
        lines.append(f"  note     : {n}")
    return "\n".join(lines)


def _tool(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    from .tools import runner
    from .tools.session import Session

    session = Session.load(args.session)
    result = runner.execute(args.name, _params(args), session=session, live=bool(args.live), env=env)
    data = result.as_dict()
    print(json.dumps(data, indent=2, default=str) if args.json else format_result(data))
    if not args.live and result.status == "planned":
        print("\nDRY RUN: nothing was sent; every request passed the guards." + ("" if session.live else
              " Open a live session (`rtpe-qa session open --live`) to send."))
    return {"ok": 0, "planned": 0, "fail": 1, "refused": 2}.get(result.status, 1)


def _session(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    from .tools import runner, session as sessions

    if args.session_cmd == "open":
        s = sessions.Session.open(args.realm, service_account=args.service_account, namespace=args.namespace,
                                  live=args.live, approval=args.approval, purpose=args.purpose, cloud=args.cloud, env=env)
        if args.json:
            print(json.dumps(s.status(), indent=2, default=str))
        else:
            w = s.where()
            print(f"session          : {s.tag} ({'LIVE' if s.live else 'dry run'})")
            print(f"realm            : {w['realm']} (alias {w['alias']}), {w['cloud']}, {w['namespace']}")
            print(f"account          : {w['account']} ({w['account_id']}), policy ask_before={s.meta['policy']}")
            print(f"tenant           : {w['tenant_id']}")
            print(f"environment      : {w['environment_id']}")
            sv = s.meta.get("serving") or {}
            print(f"served by        : " + (f"{sv.get('cluster')} {sv.get('namespace')} ({sv.get('basis')})" if sv.get("cluster")
                                            else "unknown"))
            print(f"suite            : {w['suite']}" + (f"; approval {s.meta['approval']}" if s.meta.get("approval") else ""))
            print(f"ledger           : runs/{s.tag}/ledger.jsonl")
        return 0
    if args.session_cmd == "status":
        st = sessions.Session.load(args.tag).status()
        print(json.dumps(st, indent=2, default=str) if args.json else _format_status(st))
        return 0
    if args.session_cmd == "list":
        for s in sessions.list_sessions("open" if args.open else None):
            print(f"{s['tag']}  {s['state']:<6} {'live' if s['live'] else 'dry ':<4} {s['realm']:<8} {s['account']:<20} "
                  f"{s['opened_utc']}  {s.get('purpose') or ''}")
        return 0
    if args.session_cmd == "replay":
        from .tools import replay

        s = sessions.Session.load(args.session)
        value_map = {}
        for pair in args.map or []:
            if "=" not in pair:
                raise GuardError(f"--map expects OLD=NEW, got {pair!r}.")
            old, new = pair.split("=", 1)
            value_map[old] = new.replace("${tag}", s.tag)
        print(f"replay of {args.source} in {s.tag} ({'LIVE' if args.live and s.live else 'dry run'}), "
              f"{s.meta['account']} in {s.meta['realm']}")
        rows = replay.run(args.source, s, live=bool(args.live), env=env, value_map=value_map, skip=set(args.skip or []),
                          only=set(args.only or []) or None)
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print("\n" + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + f" of {len(rows)} earlier calls. "
              f"Close with: rtpe-qa session close {s.tag}" + (" --live" if args.live else ""))
        return 0 if not counts.get("fail") and not counts.get("refused") else 1
    s = sessions.Session.load(args.tag)
    report = runner.close(s, live=bool(args.live), env=env)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    elif not args.live:
        print(f"DRY RUN: close of {s.tag} would run {len(report['planned_cleanups'])} cleanup(s):")
        for c in report["planned_cleanups"]:
            print(format_result(c))
        if s.live:
            print("\nNothing was sent. Re-run with --live to clean up for real.")
        else:
            print("\nNothing was sent. A dry session holds nothing: it is closed now.")
    else:
        print((s.folder / "report.md").read_text(encoding="utf-8"))
        print(f"Report: runs/{s.tag}/report.json, report.md, metrics.csv")
    if args.live:
        return 0 if report["result"] == "pass" else 1
    return 0


def _format_status(st: dict[str, Any]) -> str:
    w = st["where"]
    lines = [f"session {st['session']} ({st['state']}, {'live' if st['live'] else 'dry run'}): {w['realm']} / {w['account']} / "
             f"tenant {w['tenant_id']}" + (f"; approval {st['approval']}" if st.get("approval") else "")]
    lines.append(f"objects ({len(st['objects'])}):")
    for o in st["objects"]:
        lines.append(f"  {o['kind']:<15} {o['name']}" + (f" ({o['id']})" if o.get("id") else "") + (f" [{o['count']}]" if o.get("count") else ""))
    lines.append(f"pending cleanups ({len(st['pending_cleanups'])}, in this order at close):")
    for p in st["pending_cleanups"]:
        lines.append(f"  {p['cleanup']['tool']} {json.dumps(p['cleanup']['params'])}")
    lines.append(f"tools run: {len(st['tools'])}; calls {st['metrics']['calls']}, error rate {st['metrics']['error_rate']:.1%}")
    return "\n".join(lines)


def plan_for(goal: str, *, mode: str = "write", session_tag: str | None = None, dataset: str | None = None) -> dict[str, Any]:
    """plan_prerequisites with the session's account: its dataset (read mode) and whether it may create currencies."""
    from .tools import deps, tenancy
    from .tools.common import dataset_value
    from .tools.session import Session

    currency_allowed, currency = False, None
    if session_tag:
        s = Session.load(session_tag)
        target = s.target()
        dataset = dataset or (target.service_account.datasets[0] if target.service_account.datasets else None)
        try:
            tenancy.check_tool("upsert_currency", "write-own", False, target, s.meta.get("approval"), consumer=s.tag)
            currency_allowed = True
        except GuardError:
            currency_allowed = False
        currency = dataset_value(target, "currency")
    return deps.plan_prerequisites(goal, mode=mode, dataset=dataset, currency_allowed=currency_allowed,
                                   dataset_currency=currency)


def _plan(args: argparse.Namespace) -> int:
    plan = plan_for(args.goal, mode=args.mode, session_tag=args.session, dataset=args.dataset)
    if args.json:
        print(json.dumps(plan, indent=2))
        return 0
    print(f"goal: {plan['goal']} ({plan['mode']}" + (f", dataset {plan.get('dataset')}" if plan.get("dataset") else "") + ")")
    for i, step in enumerate(plan["steps"], start=1):
        if step.get("skipped"):
            print(f"  {i}. ({step['tool']} skipped: {step['why']})")
            continue
        print(f"  {i}. {step['tool']} {json.dumps(step['params'])}   # {step['why']}")
    if plan["cleanup"]:
        print("cleanup (at session close, reverse order):")
        for c in plan["cleanup"]:
            print(f"  - {c['tool']} {json.dumps(c['params'])}")
    return 0
