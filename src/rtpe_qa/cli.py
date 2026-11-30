"""Command line: rtpe-qa realms | accounts | doctor | capacity | health

Dry run is the default. A command sends requests to RTPE services only with --live (or DRY_RUN=false).
Exit codes: 0 ok, 1 checks failed, 2 a guard refused or a choice is needed.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Mapping, Sequence

from . import catalog
from .auth import AuthError, TokenProvider
from .components import health_check
from .doctor import exit_code, format_checks, run_doctor
from .http import Http
from .protected import ProtectedDataError
from .target import (
    GuardError,
    NAMESPACES,
    NeedsChoice,
    SUITES,
    candidates,
    canonical_realm,
    enabled_realms,
    resolve_target,
)


def is_live(args: argparse.Namespace, env: Mapping[str, str]) -> bool:
    return bool(getattr(args, "live", False)) or (env.get("DRY_RUN") or "").strip().lower() == "false"


def _use_os_trust_store() -> None:
    try:
        import truststore

        truststore.inject_into_ssl()
    except Exception:  # noqa: BLE001 - optional; certifi remains the fallback
        pass


def _add_target_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--realm", required=True, help="qa1, qa2 or a realm name from catalog/realms.yaml")
    parser.add_argument("--namespace", default="PODPPS", type=str.upper, choices=NAMESPACES)
    parser.add_argument("--service-account", help="name or GUID from catalog/service-accounts.yaml")
    parser.add_argument("--cloud", choices=("proscloud", "congacloud"), help="only for realms without a cataloged cloud")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rtpe-qa", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("realms", help="list enabled realms and their aliases")

    accounts = sub.add_parser("accounts", help="list valid service accounts for a realm and suite")
    accounts.add_argument("--realm", required=True)
    accounts.add_argument("--suite", required=True, choices=SUITES)
    accounts.add_argument("--dataset")

    doctor = sub.add_parser("doctor", help="check that this machine can run the agent against a realm")
    _add_target_args(doctor)
    doctor.add_argument("--offline", action="store_true", help="skip network checks")

    capacity = sub.add_parser("capacity", help="resources, last-month load and load budget of a realm")
    capacity.add_argument("--realm", required=True)
    capacity.add_argument("--service", help="evaluation, dimension, lookup, conversion, uom, prontoui, cache-broker")

    health = sub.add_parser("health", help="read-only health check (22 GETs across the 6 services)")
    _add_target_args(health)
    health.add_argument("--live", action="store_true", help="really send the requests (default is a dry run)")

    ev = sub.add_parser("eval-smoke", help="evaluate one batch per pricing method of dataset1 and check the values")
    _add_target_args(ev)
    ev.add_argument("--pm", default="all", help="'all' (PM1..PM5) or a comma list, e.g. 1,3")
    ev.add_argument("--batch", type=int, default=10, help="items per batch (default 10)")
    ev.add_argument("--version", choices=("v1", "v2"), default="v1")
    ev.add_argument("--currency", type=int, help="convert to CUR<n> (1..100); default no conversion")
    ev.add_argument("--seed", type=int, default=1, help="node selection seed (same seed, same nodes)")
    ev.add_argument("--live", action="store_true", help="really send the requests (default is a dry run)")

    probe = sub.add_parser("probe-lookup", help="read-only probe for lookup GET /table failures")
    _add_target_args(probe)
    probe.add_argument("--limit", type=int, default=100, help="max expected table names to check")
    probe.add_argument("--methods", action="store_true", help="also follow the dataset pricing methods to their lookup table ids")
    probe.add_argument("--live", action="store_true", help="really send the requests (default is a dry run)")

    ops = sub.add_parser("ops", help="list the operations of the 6 OpenAPI specs")
    ops.add_argument("--service")
    ops.add_argument("--kind", choices=("read", "write", "delete"))
    ops.add_argument("--grep", help="substring of operationId, path or summary")

    sub.add_parser("run-tag", help="print a new run tag QA<yyyymmddHHMM><4 chars> for objects this run creates")

    call = sub.add_parser("call", help="read any operation by service and operationId (reads only; same guards as the components)")
    _add_target_args(call)
    call.add_argument("service")
    call.add_argument("operation_id")
    call.add_argument("--path", action="append", metavar="K=V", help="path parameter (repeatable)")
    call.add_argument("--query", action="append", metavar="K=V", help="query parameter (repeatable)")
    call.add_argument("--header", action="append", metavar="K=V", help="header declared by the spec, e.g. pros-rtpe-cache=false (repeatable)")
    call.add_argument("--body", help="inline JSON body (read-only POSTs such as evaluation getValues)")
    call.add_argument("--body-file", help="JSON body file")
    call.add_argument("--max-chars", type=int, default=2000)
    call.add_argument("--live", action="store_true", help="really send the request (default is a dry run)")

    cov = sub.add_parser("coverage", help="operations of the specs vs what the components (and --scan sources) exercise")
    cov.add_argument("--service")
    cov.add_argument("--uncovered", action="store_true", help="list the operations that nothing covers")
    cov.add_argument("--scan", action="append", help="folder with k6/Playwright sources to grep for routes (repeatable, heuristic)")

    from . import cli_more, cli_tools

    cli_more.add_parsers(sub)
    cli_tools.add_parsers(sub)
    return parser


def _cmd_ops(args: argparse.Namespace) -> int:
    from . import openapi

    rows = []
    for op in openapi.load_operations():
        kind = openapi.classify(op)
        if args.service and op.service != args.service:
            continue
        if args.kind and kind != args.kind:
            continue
        if args.grep and args.grep.lower() not in f"{op.operation_id} {op.path} {op.summary}".lower():
            continue
        flag = "!" if openapi.is_forbidden(op) else ("~" if openapi.is_disruptive(op) else " ")
        rows.append(f"{op.service:<11}{kind:<7}{op.method:<7}{flag} {op.path}   ({op.operation_id})")
    print("\n".join(rows))
    print(f"\n{len(rows)} operations.  ! = forbidden (bulk/tenant-wide)   ~ = disruptive (EC account)")
    return 0


def _cmd_call(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    from . import generic, openapi

    op = openapi.find(args.service, args.operation_id)
    kind = openapi.classify(op)
    if kind != "read":
        raise GuardError(
            f"{op.key} is a {kind}: `rtpe-qa call` only reads. Writes and deletes run inside a recipe, which creates its "
            "own objects and deletes them in the same run (CLAUDE.md rule 4; user decision 2026-11-27). Start from "
            f"`rtpe-qa example {op.service} {op.operation_id}`."
        )
    from .executors import suite_target

    target = suite_target("health", args.realm, namespace=args.namespace, service_account=args.service_account,
                          cloud=args.cloud, env=env)  # reads only: an explicit EC account resolves to its heavy target
    http = Http(dry_run=not is_live(args, env))
    tokens = TokenProvider(target, http, dry_run=http.dry_run, env=env)
    client = generic.GenericClient(target, http, tokens)
    planned = client.plan(
        args.service,
        args.operation_id,
        path=generic.parse_kv(args.path),
        query=generic.parse_kv(args.query),
        body=generic.parse_body(args.body, args.body_file),
        headers=generic.parse_kv(args.header),
    )
    print(target.describe())
    print(f"\n{planned.describe()}")
    for note in planned.notes:
        print(f"  guard: {note}")
    if http.dry_run:
        print("\nDRY_RUN: nothing was sent. Guards passed. Re-run with --live to send it.")
        return 0
    try:
        result = client.call(planned, max_chars=args.max_chars)
    finally:
        http.close()
    print(f"\nHTTP {result.status}  {result.elapsed_ms:.0f} ms\n{result.body}")
    return 0 if result.status < 400 else 1


def _cmd_coverage(args: argparse.Namespace) -> int:
    from pathlib import Path

    from . import coverage

    report = coverage.build_report(args.service, [Path(p) for p in args.scan] if args.scan else None)
    print(coverage.format_report(report, uncovered=args.uncovered))
    return 0


def _cmd_eval_smoke(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    from .components import evaluation

    target = resolve_target(
        args.realm,
        suite="smoke",
        dataset="dataset1",
        namespace=args.namespace,
        service_account=args.service_account,
        cloud=args.cloud,
        env=env,
    )
    limit = evaluation.max_pricing_method(target)
    pms = list(range(1, limit + 1)) if args.pm == "all" else [int(p) for p in args.pm.split(",")]
    for pm in pms:
        if not 1 <= pm <= limit:
            raise GuardError(f"PM{pm} is not usable: dataset1 is used only up to PM{limit}.")
    if not 1 <= args.batch <= 1000:
        raise GuardError("--batch must be between 1 and 1000.")
    print(target.describe())
    if not is_live(args, env):
        print(f"\nDRY_RUN: nothing was sent. {len(pms)} POST requests planned ({args.batch} items each, seed {args.seed}):")
        for pm in pms:
            print(f"  POST {evaluation.build_url(target, pm, version=args.version, currency=args.currency)}")
        print("\nEvaluating changes no data. Re-run with --live to send them.")
        return 0
    http = Http(dry_run=False)
    try:
        tokens = TokenProvider(target, http, dry_run=False, env=env)
        results = evaluation.smoke(
            target, http, tokens, pms=pms, batch_size=args.batch, seed=args.seed, version=args.version, currency=args.currency
        )
    finally:
        http.close()
    print()
    print(evaluation.summarize(results))
    ok = all(r.ok for r in results)
    _write_report("eval-smoke", target, evaluation.summarize(results), results, ok)
    return 0 if ok else 1


def _write_report(kind: str, target, text: str, data, ok: bool) -> None:
    """Live runs only: runs/<new run tag>/<kind>.json|md (the source of `rtpe-qa verified --record`)."""
    from . import report
    from .protected import new_run_tag

    path = report.write(new_run_tag(), kind, target, live=True, summary_text=text, data=data, ok=ok)
    print(f"\nReport: {path}")


def _cmd_probe_lookup(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    from .components import lookup_probe

    target = resolve_target(
        args.realm, suite="health", namespace=args.namespace, service_account=args.service_account, cloud=args.cloud, env=env
    )
    print(target.describe())
    plan = lookup_probe.build_plan(target, args.limit)
    if not is_live(args, env):
        print(f"\nDRY_RUN: nothing was sent. {len(plan)} GET requests planned:")
        for label, url, headers in plan:
            extra = " ".join(f"{k}: {v}" for k, v in headers.items())
            print(f"  GET {url}  {extra}")
        if args.methods:
            names = lookup_probe.expected_method_names(target)
            print(f"  + GET {target.service_base_url('evaluation')}/method/name/<name> for {len(names)} methods: {', '.join(names)}")
            print("  + GET /table/id/<uuid> for every UUID those methods reference (at most 200)")
        print("\nRe-run with --live to send them.")
        return 0
    http = Http(dry_run=False)
    try:
        tokens = TokenProvider(target, http, dry_run=False, env=env)
        results = lookup_probe.run(target, http, tokens, args.limit)
        followed = lookup_probe.follow_methods(target, http, tokens) if args.methods else None
    finally:
        http.close()
    print()
    print(lookup_probe.summarize(results))
    if followed:
        print(lookup_probe.summarize_methods(*followed))
    return 0


def _cmd_realms() -> int:
    data = catalog.load("realms")
    aliases = data.get("aliases", {})
    for realm in sorted(enabled_realms()):
        info = data["realms"][realm]
        alias = next((a for a, c in aliases.items() if c == realm), "-")
        print(f"{realm:<10} alias={alias:<4} cloud={info['cloud']:<10} tier={info['tier']}")
    return 0


def _cmd_accounts(args: argparse.Namespace) -> int:
    realm, _alias, info = canonical_realm(args.realm)
    found = candidates(realm, info["tier"], args.suite, args.dataset)
    if not found:
        print("No service account is registered for that realm, suite and dataset.")
        return 2
    for account in found:
        datasets = ",".join(account.datasets) or "-"
        print(f"{account.name:<20} {account.id}  tenant={account.tenant_id or '-'}  datasets={datasets}")
    return 0


def _cmd_doctor(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    checks = run_doctor(
        args.realm,
        namespace=args.namespace,
        service_account=args.service_account,
        cloud=args.cloud,
        offline=args.offline,
        env=env,
    )
    print(format_checks(checks))
    return exit_code(checks)


def _cmd_health(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    target = resolve_target(
        args.realm,
        suite="health",
        namespace=args.namespace,
        service_account=args.service_account,
        cloud=args.cloud,
        env=env,
    )
    print(target.describe())
    plan = health_check.build_plan(target)
    if not is_live(args, env):
        print(f"\nDRY_RUN: nothing was sent. {len(plan)} requests planned:")
        print(health_check.format_plan(plan))
        print("\nRe-run with --live to send them.")
        return 0
    http = Http(dry_run=False)
    try:
        tokens = TokenProvider(target, http, dry_run=False, env=env)
        results = health_check.run(target, http, tokens)
    finally:
        http.close()
    print()
    print(health_check.summarize(results))
    ok = health_check.all_failures_known(results)
    _write_report("health", target, health_check.summarize(results), results, ok)
    return 0 if ok else 1


def _more_errors() -> tuple[type[Exception], ...]:
    from .observability.prometheus import PromError
    from .recipe import RecipeError
    from .sweep import Unresolved

    return (RecipeError, Unresolved, PromError)


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    _use_os_trust_store()
    args = build_parser().parse_args(argv)
    from .localsettings import for_live_run

    live = bool(getattr(args, "live", False)) or (env.get("DRY_RUN") or "").strip().lower() == "false"
    env = for_live_run(env, live=live, realm=getattr(args, "realm", None))
    try:
        if args.cmd == "realms":
            return _cmd_realms()
        if args.cmd == "accounts":
            return _cmd_accounts(args)
        if args.cmd == "doctor":
            return _cmd_doctor(args, env)
        if args.cmd == "capacity":
            from .capacity import format_realm

            print(format_realm(canonical_realm(args.realm)[0], args.service))
            return 0
        if args.cmd == "health":
            return _cmd_health(args, env)
        if args.cmd == "probe-lookup":
            return _cmd_probe_lookup(args, env)
        if args.cmd == "eval-smoke":
            return _cmd_eval_smoke(args, env)
        if args.cmd == "ops":
            return _cmd_ops(args)
        if args.cmd == "run-tag":
            from .protected import new_run_tag

            print(new_run_tag())
            return 0
        if args.cmd == "call":
            return _cmd_call(args, env)
        if args.cmd == "coverage":
            return _cmd_coverage(args)
        from . import cli_more, cli_tools

        if args.cmd in cli_tools.COMMANDS:
            return cli_tools.run(args, env)
        if args.cmd in cli_more.COMMANDS:
            return cli_more.run(args, env)
    except NeedsChoice as exc:
        print(f"Choose a service account (--service-account):", file=sys.stderr)
        for account in exc.candidates:
            datasets = ",".join(account.datasets) or "-"
            print(f"  {account.name:<20} {account.id}  tenant={account.tenant_id or '-'}  datasets={datasets}", file=sys.stderr)
        return 2
    except (GuardError, ProtectedDataError, KeyError, *_more_errors()) as exc:
        print(f"Refused: {exc.args[0] if isinstance(exc, KeyError) else exc}", file=sys.stderr)
        return 2
    except AuthError as exc:
        print(f"Auth error: {exc}", file=sys.stderr)
        return 1
    return 0
