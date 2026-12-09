"""CLI commands for the scenario toolkit: sweep, recipe, security, load, k6-suite, playwright, compare,
preflight, example. Wired into rtpe_qa.cli. Dry run is the default for every command that sends requests."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import httpx

from . import catalog, longrun
from .auth import TokenProvider
from .generic import GenericClient, parse_kv
from .http import Http
from .protected import DataGuard, new_run_tag
from .target import GuardError, resolve_target


def _is_live(args: argparse.Namespace, env: Mapping[str, str]) -> bool:
    return bool(getattr(args, "live", False)) or (env.get("DRY_RUN") or "").strip().lower() == "false"


def _target_args(p: argparse.ArgumentParser, *, live: bool = True) -> None:
    from .cli import APPROVAL_HELP
    from .target import NAMESPACES

    p.add_argument("--realm", required=True, help="qa1, qa2 or a realm name from catalog/realms.yaml")
    p.add_argument("--namespace", default="PODPPS", type=str.upper, choices=NAMESPACES)
    p.add_argument("--service-account", help="name or GUID from catalog/service-accounts.yaml")
    p.add_argument("--approval", help=APPROVAL_HELP)
    p.add_argument("--cloud", choices=("proscloud", "congacloud"))
    p.add_argument("--testid", help="report folder under runs/ (default: a new run tag)")
    if live:
        p.add_argument("--live", action="store_true", help="really send the requests (default is a dry run)")


def add_parsers(sub: Any) -> None:
    sw = sub.add_parser("sweep", help="every GET of the specs parameterized from the datasets, with contract checks")
    _target_args(sw)
    sw.add_argument("--service", action="append", help="limit to a service (repeatable)")
    sw.add_argument("--operation", help="limit to one operationId (with --service)")
    sw.add_argument("--pause", type=float, default=0.0, help="seconds between requests")
    sw.add_argument("--smoke", action="store_true", help="only the smoke subset of the sweep (`smoke_reads` in catalog/sweep.yaml)")
    sw.add_argument("--fixture", help="read the objects of a run-owned fixture instead of a dataset: ec_own (the EC "
                                      "accounts' own run-tagged mini dataset, catalog/load-reads.yaml), created before the "
                                      "GETs and deleted after them")

    rc = sub.add_parser("recipe", help="functional / e2e scenarios from recipes/*.yaml")
    rsub = rc.add_subparsers(dest="recipe_cmd", required=True)
    rsub.add_parser("list", help="list the recipes")
    rg = rsub.add_parser("generate", help="regenerate recipes/lifecycle-*.yaml from catalog/lifecycles.yaml")
    rg.add_argument("--check", action="store_true", help="only report generated recipes that are missing or out of date")
    rr = rsub.add_parser("run", help="run a recipe (cleanups always run)")
    rr.add_argument("name")
    _target_args(rr)
    rr.add_argument("--run-tag", help="read-only recipes only: tag of an earlier run whose data they read")

    sec = sub.add_parser("security", help="security checks: service level (read-only) or --operations (auth probes on every endpoint)")
    _target_args(sec)
    sec.add_argument("--operations", action="store_true",
                     help="S1-S4 auth probes on every operation not excluded by rule (writes included; run-tagged names only)")
    sec.add_argument("--service", action="append", help="with --operations: limit to a service (repeatable)")
    sec.add_argument("--operation", help="with --operations: one operationId (with --service)")
    sec.add_argument("--pause", type=float, default=0.0, help="with --operations: seconds between requests")
    sec.add_argument("--retry-from", metavar="TESTID",
                     help="with --operations: probe only the operations that did not pass in that earlier report "
                          "(runs/<TESTID>/security-operations.json); the probes get a new run tag")
    sec.add_argument("--match", metavar="REGEX",
                     help="with --operations: only operationIds matching this regex, e.g. '^updateAttributeValue' "
                          "(combines with --service and --retry-from)")

    ld = sub.add_parser("load", help="load / stepped / spike / soak / breakpoint / baseline runs with k6 (read requests only)")
    _target_args(ld)
    ld.add_argument("--profile", required=True, help="see catalog/load-profiles.yaml")
    ld.add_argument("--workload", help="see catalog/load-profiles.yaml workloads, or a generated read workload reads-<service>-<dataset>")
    ld.add_argument("--service", help="the generated read workload of this service (every eligible read endpoint, catalog/load-reads.yaml)")
    ld.add_argument("--dataset", help="dataset of the generated read workload (default: the account's, dataset1 for control-developers)")
    ld.add_argument("--rate", type=float, help="target rps (load, spike, soak; top of stepped); generated workloads default to the budget")
    ld.add_argument("--base", type=float, help="baseline rps of a spike")
    ld.add_argument("--duration", help="hold time, e.g. 10m, 4h")
    ld.add_argument("--p99-ms", type=float, help="client-side p99 gate")
    ld.add_argument("--allow-above-budget", action="store_true", help="exceed the capacity ceiling (you take responsibility)")
    ld.add_argument("--prom-rw", action="store_true", help="send k6 metrics to the realm's Prometheus remote write")
    ld.add_argument("--record-baseline", action="store_true", help="baseline profile: record the per-endpoint p95/p99 of a passing run")
    ld.add_argument("--max-endpoints", type=int, metavar="N",
                    help="generated read workloads: only N dataset endpoints (dataset ones first, by key) and no run-owned "
                         "fixture; with --profile baseline the rate is N x 0.2 rps, so a lower rate still gives each loaded "
                         "endpoint enough samples for a performance verdict (the others get none)")
    ld.add_argument("--match", metavar="REGEX",
                    help="generated read workloads: only the endpoints whose operationId matches (searched), e.g. "
                         "'Attribute' or '^search'; the run-owned fixture runs only when one of its reads matches; "
                         "with --profile baseline the rate is the selected endpoints x 0.2 rps")
    ld.add_argument("--allow-long", action="store_true",
                    help="allow a live run planned longer than 10 min: only when the user explicitly asks for a long test "
                         "in that request (user decision 2026-11-28: no long tests)")

    lp = sub.add_parser("load-plan", help="dry run of the read load of every service: endpoints, rates vs budget, durations, requests")
    _target_args(lp, live=False)
    lp.add_argument("--service", action="append", help="limit to a service (repeatable)")
    lp.add_argument("--profile", action="append", help="profiles to plan (repeatable; default: baseline stepped spike soak)")
    lp.add_argument("--dataset", help="dataset of the read workloads (default: the account's)")

    ks = sub.add_parser("k6-suite", help="run scenarios of the existing k6 RTPEPerformanceTestSuite with the agent's target")
    ks.add_argument("scenario", nargs="+", help="one or more scenarios (catalog/executors.yaml); cleanups always run at the end")
    _target_args(ks)
    ks.add_argument("--run-tag", help="RESOURCE_PREFIX of an earlier run, only for scenarios that read its data (never deletes)")
    ks.add_argument("--env", action="append", metavar="K=V", help="extra k6 variable (repeatable), e.g. RATE=10")
    ks.add_argument("--allow-long", action="store_true",
                    help="allow live load-type scenarios (their duration is set by the script, so they count as long): only "
                         "when the user explicitly asks for a long test in that request (user decision 2026-11-28)")

    kl = sub.add_parser("k6-legacy", help="run legacy k6 scripts or flows (tools/k6) with the agent's guards; --list shows them")
    kl.add_argument("items", nargs="*", help="script paths relative to tools/k6, or flow names (catalog/legacy-k6.yaml)")
    kl.add_argument("--list", action="store_true", help="list the cataloged scripts, their status and the flows")
    kl.add_argument("--realm", help="qa1, qa2 or a realm name from catalog/realms.yaml")
    kl.add_argument("--namespace", default="PODPPS", type=str.upper, choices=("POD", "PODPPS"))
    kl.add_argument("--service-account", help="name or GUID from catalog/service-accounts.yaml")
    kl.add_argument("--approval", help="approval id of catalog/approvals.yaml (accounts that need the user's approval "
                                       "before every use: it must cover the account, the realm and k6-legacy)")
    kl.add_argument("--cloud", choices=("proscloud", "congacloud"))
    kl.add_argument("--run-tag", help="CODE of an earlier run, only for scripts that read its data (never writes or deletes)")
    kl.add_argument("--env", action="append", metavar="K=V", help="tuning knob for the scripts (rate, duration, sizes)")
    kl.add_argument("--live", action="store_true", help="really start k6 (default is a dry run)")
    kl.add_argument("--allow-long", action="store_true",
                    help="allow live load-type scripts (their duration is set by the script, so they count as long): only "
                         "when the user explicitly asks for a long test in that request (user decision 2026-11-28)")

    inv = sub.add_parser("inventory", help="static-analysis snapshot of the external suites (catalog/suite-routes.yaml)")
    inv.add_argument("--refresh", action="store_true", help="rescan the suite folders and rewrite the snapshot")
    inv.add_argument("--check", action="store_true", help="report what changed in the sources since the snapshot")
    inv.add_argument("--local-k6", nargs="?", const=r"C:\RAFA\SCRIPTS\K6", metavar="PATH",
                     help="inventory of the user's local k6 scripts (read only) -> catalog/local-k6.yaml")

    mx = sub.add_parser("matrix", help="endpoint x test-type matrix: which existing executors cover each operation")
    mx.add_argument("--service")
    mx.add_argument("--json", action="store_true", help="print the full matrix as JSON")
    mx.add_argument("--executors", action="store_true", help="list the executors (ids for `rtpe-qa test --executor`)")
    mx.add_argument("--write", action="store_true", help="regenerate docs/test-matrix.md and docs/test-matrix.json")

    cp = sub.add_parser("components", help="component manifests (components/*.yaml): list, or --validate them")
    cp.add_argument("--validate", action="store_true")

    from .coverage import type_catalog

    ts = sub.add_parser("test", help="plan (and with --live run) the best existing executor for a service/operation and test type")
    ts.add_argument("--service", required=True, choices=("conversion", "dimension", "evaluation", "lookup", "prontoui", "uom"))
    ts.add_argument("--operation", help="operationId (rtpe-qa ops --service <svc>); omit for the whole service")
    ts.add_argument("--path", help="'METHOD /route' instead of --operation, e.g. 'GET /table/name/{table-name}' or a concrete path")
    ts.add_argument("--type", required=True, choices=tuple(type_catalog()["types"]))
    _target_args(ts)
    ts.add_argument("--dataset", help="dataset the test must use (catalog/datasets.yaml)")
    ts.add_argument("--run-tag", help="reuse the run tag of an earlier run")
    ts.add_argument("--executor", help="force one executor id (rtpe-qa matrix --executors)")
    ts.add_argument("--allow-long", action="store_true",
                    help="allow a live load-type run planned longer than 10 min (or of unknown duration): only when the user "
                         "explicitly asks for a long test in that request (user decision 2026-11-28)")

    pw = sub.add_parser("playwright", help="run groups of the Playwright RTPE-API-Test-Suite (verify, gateway, load, delete)")
    pw.add_argument("group", nargs="+", help="one or more groups; load is always followed by delete (same CODE)")
    _target_args(pw)
    pw.add_argument("--code", help="CODE of an earlier run, only for verify/gateway (they read its data; never deletes)")
    pw.add_argument("--env", action="append", metavar="K=V")

    cmp_ = sub.add_parser("compare", help="degradation analysis: Prometheus baseline window vs current window, or a load run "
                                          "against the same window a day earlier (--run)")
    cmp_.add_argument("--realm", required=True)
    cmp_.add_argument("--namespace", default="PODPPS", type=str.upper)
    cmp_.add_argument("--service", action="append", help="default: all RTPE services")
    cmp_.add_argument("--baseline", help="'26h..24h', '2026-11-18T10:00/2026-11-18T12:00' or '24h' (required without --run)")
    cmp_.add_argument("--current", default="2h")
    cmp_.add_argument("--step", default="60s")
    cmp_.add_argument("--run", action="append", metavar="TESTID",
                      help="a live load run: its k6 window vs the same window --baseline-shift earlier, server vs client side; "
                           "written to runs/<testid>/compare-server.json|md (repeatable)")
    cmp_.add_argument("--baseline-shift", default="24h", help="with --run: how far back the quiet baseline window is (default 24h)")
    cmp_.add_argument("--prometheus", help="key of prometheus_endpoints to read (default: the one that serves the agent's "
                                           "requests to the realm, catalog/observability.yaml serving)")
    cmp_.add_argument("--urls", action="store_true", help="print one query URL per window to open in a browser (no token needed)")
    cmp_.add_argument("--baseline-json", action="append", help="saved JSON of a baseline URL (from --urls; repeatable)")
    cmp_.add_argument("--current-json", action="append", help="saved JSON of a current URL (from --urls; repeatable)")

    pf = sub.add_parser("preflight", help="noise control: network probes + control workload (read-only)")
    _target_args(pf)
    pf.add_argument("--samples", type=int, default=5)
    pf.add_argument("--control", type=int, default=20)
    pf.add_argument("--cov-max", type=float, default=0.5)

    ex = sub.add_parser("example", help="skeleton JSON body of an operation from the spec (starting point for a recipe)")
    ex.add_argument("service")
    ex.add_argument("operation_id")

    lo = sub.add_parser("leftovers", help="read-only: objects carrying a run tag (after a run, or earlier runs'); never deletes")
    _target_args(lo)
    group = lo.add_mutually_exclusive_group(required=True)
    group.add_argument("--run-tag", help="the tag to look for (lists and the names the recipes and probes use)")
    group.add_argument("--any-tag", action="store_true", help="any run tag QA<yyyymmddHHMM><4> (list endpoints only)")
    lo.add_argument("--service", action="append", help="limit to a service (repeatable)")

    vf = sub.add_parser("verified", help="verified live: record the results of live runs per operation (catalog/verified-live.yaml)")
    vf.add_argument("--record", nargs="*", metavar="TESTID",
                    help="record these live runs (runs/<TESTID>/); no TESTID = every live report under runs/")

    ac = sub.add_parser("approved-cleanup",
                        help="delete ONE leftover (GET, one DELETE, GET): an approval of catalog/approved-cleanups.yaml, "
                             "or --standing for a run-tagged object whose create a run report of the agent records")
    ac.add_argument("approval", nargs="?", help="approval id in catalog/approved-cleanups.yaml (explicit user approval)")
    ac.add_argument("--standing", action="store_true",
                    help="standing approval (user decision 2026-11-27): the entry is built from the run's own report")
    ac.add_argument("--run-tag", help="with --standing: the run that created the object")
    ac.add_argument("--object", help="with --standing: the exact object name, as that run's report records it")
    _target_args(ac)

    wh = sub.add_parser("whoami", help="read-only: tenant and environment the services resolve for an account "
                                       "(uom GET /user-details); the token is never printed")
    _target_args(wh)

    from .target import NAMESPACES

    rk = sub.add_parser("route-check", help="which cluster serves an entrance (a realm's hosts for one namespace): a short "
                                            "read-only marker burst (<= 2 min, <= 5 rps per service), then the counters of "
                                            "both clusters; --record writes catalog/serving.yaml")
    rk.add_argument("--realm", help="qa1, qa2 or a realm name from catalog/realms.yaml (not with --analyze)")
    rk.add_argument("--namespace", default="PODPPS", type=str.upper, choices=NAMESPACES)
    rk.add_argument("--service-account", help="name or GUID from catalog/service-accounts.yaml")
    rk.add_argument("--approval", help="approval id of catalog/approvals.yaml (accounts that need the user's approval "
                                       "before every use: it must cover the account, the realm and route-check)")
    rk.add_argument("--cloud", choices=("proscloud", "congacloud"))
    rk.add_argument("--testid", help="report folder under runs/ (default: a new run tag)")
    rk.add_argument("--live", action="store_true", help="really send the marker (default is a dry run)")
    rk.add_argument("--service", action="append", help="limit to a service (repeatable; default: conversion, dimension, "
                                                       "evaluation, lookup and, through PODPPS, uom and prontoui)")
    rk.add_argument("--rate", type=float, help="marker rps per service (default 5; at most 5 and the lowest budget ceiling)")
    rk.add_argument("--duration", help="marker duration (default 2m; at most 120 s)")
    rk.add_argument("--record", action="store_true", help="write a conclusive result to catalog/serving.yaml")
    rk.add_argument("--marker", help="the marker's values: a dataset the account holds (default: the first with a marker), "
                                     "or own-lists (one read of each service's own list picks an item; the default for "
                                     "an account that holds no dataset, such as the RTPE-EC accounts)")
    rk.add_argument("--auth", choices=("none", "malformed", "unsigned", "other-service"),
                    help="where a security probe kind lands: the markers are refused requests sent with no token (S1), a "
                         "malformed token (S2), an unsigned JWT (S3) or another service's token (S4); recorded under the "
                         "entrance's probes in catalog/serving.yaml")
    rk.add_argument("--analyze", metavar="TESTID", help="analyze the burst of an earlier run from its report (read-only "
                                                        "Prometheus queries; nothing is sent to the services)")

    qc = sub.add_parser("quiet-check", help="read-only: are the daily pipelines quiet on a cluster? busy windows "
                                            "(catalog/load-reads.yaml), the pipelines' k6 series and the RTPE request "
                                            "rate and CPU vs the last quiet night (Prometheus reads only)")
    qc.add_argument("--cluster", default="qa2usc", help="cluster of catalog/observability.yaml (default qa2usc)")
    qc.add_argument("--duration", default="5m", help="span of the planned run to check against the busy windows (default 5m)")


COMMANDS = ("sweep", "recipe", "security", "load", "k6-suite", "playwright", "compare", "preflight", "example",
            "k6-legacy", "inventory", "matrix", "components", "test", "leftovers", "verified", "approved-cleanup", "whoami",
            "load-plan", "route-check", "quiet-check")


def _client(args: argparse.Namespace, env: Mapping[str, str], *, suite: str, dataset: str | None = None,
            tag: str | None = None) -> tuple[GenericClient, bool, str]:
    """tag: a run tag passed in by the user marks the guard as reused (read-only, user decision 2026-11-27).
    An explicitly chosen EC account means the heavy target (as for the external suites); a recipe that is not heavy
    still never sends a disruptive operation (rtpe_qa.recipe)."""
    from .target import ec_account

    if ec_account(getattr(args, "service_account", None)):
        suite = "heavy"
    target = resolve_target(args.realm, suite=suite, namespace=args.namespace, service_account=args.service_account,
                            dataset=dataset, cloud=getattr(args, "cloud", None), env=env)
    live = _is_live(args, env)
    http = Http(dry_run=not live)
    tokens = TokenProvider(target, http, dry_run=not live, env=env)
    client = GenericClient(target, http, tokens, guard=DataGuard(tag or new_run_tag(), reused=tag is not None))
    testid = getattr(args, "testid", None) or client.guard.run_tag
    from .cli import live_gate
    from .tools import tenancy

    tenancy.note_run(testid)  # the run that would use up a one-time approval
    live_gate(target, live)
    return client, live, testid


def _report(kind: str, client: GenericClient, live: bool, testid: str, text: str, data: Any, ok: bool | None, next_step: str = "") -> None:
    from . import report

    if not live:
        return
    path = report.write(testid, kind, client.target, live=live, summary_text=text, data=data, ok=ok, next_step=next_step)
    print(f"\nReport: {path}")


def run(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    cmd = args.cmd
    if cmd == "example":
        from . import openapi, schema

        op = openapi.find(args.service, args.operation_id)
        body = schema.example(op.service, openapi.request_schema(op))
        print(f"{op.method} {op.path}  ({op.key}, {openapi.classify(op)})")
        print("path params : " + (", ".join(op.path_params) or "-"))
        print("query params: " + (", ".join(f"{p.name}{'*' if p.required else ''}" for p in op.params if p.where == "query") or "-"))
        print("headers     : " + (", ".join(p.name for p in op.params if p.where == "header") or "-"))
        print("success     : " + ", ".join(map(str, openapi.success_statuses(op))))
        print(json.dumps(body, indent=2) if body is not None else "(no body)")
        return 0
    if cmd == "recipe":
        return _recipe(args, env)
    if cmd == "sweep":
        return _sweep(args, env)
    if cmd == "security":
        return _security(args, env)
    if cmd == "load":
        return _load(args, env)
    if cmd == "load-plan":
        return _load_plan(args, env)
    if cmd in ("k6-suite", "playwright"):
        return _suite(args, env)
    if cmd == "compare":
        return _compare(args, env)
    if cmd == "preflight":
        return _preflight(args, env)
    if cmd == "k6-legacy":
        return _k6_legacy(args, env)
    if cmd == "inventory":
        return _inventory(args)
    if cmd == "matrix":
        return _matrix(args)
    if cmd == "components":
        return _components(args)
    if cmd == "test":
        return _test(args, env)
    if cmd == "leftovers":
        return _leftovers(args, env)
    if cmd == "verified":
        return _verified(args)
    if cmd == "approved-cleanup":
        return _approved_cleanup(args, env)
    if cmd == "whoami":
        return _whoami(args, env)
    if cmd == "route-check":
        return _route_check(args, env)
    if cmd == "quiet-check":
        return _quiet_check(args, env)
    raise GuardError(f"Unknown command {cmd}")


def _quiet_check(args, env) -> int:
    from . import load, quiet, routing
    from .observability.prometheus import for_realm

    if args.cluster not in routing.clusters():
        raise GuardError(f"Unknown cluster {args.cluster!r}: one of {', '.join(routing.clusters())}.")
    http = Http(dry_run=False)
    try:
        prom = for_realm(quiet.pipeline_prometheus(args.cluster), http, env)
        result = quiet.check_live(prom, seconds=load.seconds(args.duration), cluster=args.cluster)
    finally:
        http.close()
    print(result.text())
    if not result.quiet:
        start = quiet.next_quiet(args.cluster, load.seconds(args.duration))
        print(f"next start outside the busy windows for {args.duration}: {start:%a %H:%M} UTC")
    return 0 if result.quiet else 1


def _quiet_gate(target, services, seconds: float, what: str, env: Mapping[str, str], http: Http):
    """Before a live run: refused inside a busy window of a cluster the run could land on; where that cluster has busy
    windows (qa2usc), the live check too (pipeline k6 series, RTPE traffic). Returns the in-run watcher, or None."""
    from . import quiet
    from .observability.prometheus import PromError, for_realm

    quiet.check(target, services, seconds, what)
    watched = sorted(c for c in quiet.clusters_for(target, services) if quiet.windows(c))
    watch = None
    for cluster in watched:
        try:
            prom = for_realm(quiet.pipeline_prometheus(cluster), http, env)
        except PromError as exc:
            raise GuardError(f"{what}: the quiet check of {cluster} cannot read its Prometheus ({exc}): not sent "
                             f"({quiet.DECISION}).") from exc
        result = quiet.check_live(prom, seconds=seconds, cluster=cluster)
        print(result.text())
        if not result.quiet:
            raise GuardError(f"{what}: {cluster} is not quiet now (see above): wait, never overlap a daily pipeline "
                             f"({quiet.DECISION}).")
        watch = quiet.watcher(prom)
    return watch


def _route_check_proms(http: Http, env: Mapping[str, str]) -> dict[str, Any]:
    """A client for each cluster's Prometheus (only the two the agent may read), or the error that prevents it."""
    from . import routing
    from .observability.prometheus import PromError, for_realm

    out: dict[str, Any] = {}
    for c in routing.clusters().values():
        try:
            prom = for_realm(c["prometheus"], http, env)
            prom.count_targets()  # reachable from here (read-only)
            out[c["prometheus"]] = prom
        except (PromError, httpx.HTTPError) as exc:
            out[c["prometheus"]] = PromError(f"{c['prometheus']}: {type(exc).__name__}: {exc}")
    return out


def _route_check_finish(data: dict[str, Any], path_json: Path, env: Mapping[str, str], record: bool,
                        sleep=time.sleep) -> int:
    """Wait until the counted window is stored, analyze it, update the report, record a conclusive result."""
    from . import routecheck

    wait = routecheck.ready_at(data["burst"]) - time.time()
    if wait > 0:
        print(f"\nWaiting {wait:.0f} s until the counted window is scraped and stored ...", flush=True)
        sleep(wait)
    http = Http(dry_run=False)
    try:
        fresh = routecheck.analyze(data, _route_check_proms(http, env))
    finally:
        http.close()
    if data.get("analysis") and not any("error" not in c for r in fresh["services"].values() for c in r["candidates"]):
        print("\n" + routecheck.format_analysis({**data, "analysis": fresh}))  # no cluster could be read: keep what the report holds
        print(f"\nNo cluster could be read: runs/{data['testid']}/{routecheck.KIND}.json keeps its earlier analysis "
              f"({'conclusive' if data['analysis'].get('conclusive') else 'not conclusive'}); nothing recorded.")
        return 1
    data["analysis"] = fresh
    text = routecheck.format_analysis(data)
    rep = json.loads(path_json.read_text(encoding="utf-8"))
    who = rep.get("who") or {}  # the measurement holds for the tenant and environment of the account that sent the marker
    data.setdefault("account", who.get("service_account"))
    data.setdefault("tenant_id", who.get("tenant"))
    data.setdefault("environment_id", who.get("environment"))
    rep["data"] = data
    rep["result"] = "pass" if data["analysis"]["conclusive"] else "fail"
    path_json.write_text(json.dumps(rep, indent=2, default=str), encoding="utf-8")
    md = path_json.with_suffix(".md")
    head = md.read_text(encoding="utf-8").split("```", 1)[0] if md.is_file() else f"# route-check - {data['testid']}\n\n"
    md.write_text(head + "```\n" + text + "\n```\n", encoding="utf-8")
    print("\n" + text)
    if record:
        written = routecheck.record_result(data)
        print(f"\nRecorded: {written}" if written else "\nNot recorded: the result is not conclusive.")
    print(f"\nReport: {path_json}")
    return 0 if data["analysis"]["conclusive"] else 1


def _route_check(args, env) -> int:
    import shutil

    from . import load, longrun, pause, report, routecheck

    if args.analyze:
        path = report.runs_dir() / args.analyze / f"{routecheck.KIND}.json"
        if not path.is_file():
            raise GuardError(f"No route-check report runs/{args.analyze}/{routecheck.KIND}.json.")
        data = json.loads(path.read_text(encoding="utf-8"))["data"]
        print(f"route-check {args.analyze}: entrance {data['entrance']}, burst {data['burst']['start_utc']} .. "
              f"{data['burst']['end_utc']} (read-only Prometheus queries; nothing is sent to the services)")
        return _route_check_finish(data, path, env, args.record)
    if not args.realm:
        raise GuardError("route-check: give --realm (or --analyze <testid>).")
    client, live, testid = _client(args, env, suite="load")
    target = client.target
    markers = routecheck.config().get("markers") or {}
    dataset = args.marker or next((d for d in target.service_account.datasets if d in markers), routecheck.OWN)
    if dataset not in markers:
        raise GuardError(f"route-check: no marker {dataset!r} in catalog/route-check.yaml (" + ", ".join(markers) + ").")
    print(target.describe())

    def fetch(service: str, op_id: str, query: dict[str, str]) -> Any:  # the own lists, read once before the burst
        from .sweep import Unresolved

        res = client.call(client.plan(service, op_id, query=query), max_chars=200)
        if res.status != 200:
            raise Unresolved(f"{service}.{op_id} -> HTTP {res.status}")
        return res.data

    p = routecheck.plan(client, services=args.service, rate=args.rate, duration=args.duration, dataset=dataset, env=env,
                        fetch=fetch if live else None, auth=args.auth or "default")
    print()
    print(p.describe())
    if not live:
        print("\nDRY_RUN: nothing was sent. Re-run with --live (and --record to write catalog/serving.yaml).")
        return 0
    pause.check_load(target.realm, "route-check marker burst")
    longrun.check(load.seconds(p.duration), allow_long=False, what="route-check marker burst",
                  limit_s=longrun.limit_for(target.service_account.name))
    w = routecheck.config()["window"]
    quiet_http = Http(dry_run=False)
    try:  # the burst and its counted window (before, after) stay outside the daily pipelines' busy windows
        _quiet_gate(target, p.services, load.seconds(p.duration) + w["after_s"] + w["settle_s"], "route-check marker burst",
                    env, quiet_http)
    finally:
        quiet_http.close()
    if shutil.which("k6") is None:
        raise GuardError("k6 is not installed or not on PATH (the agent never installs it).")
    try:
        burst = routecheck.send(p, client, run_dir=report.runs_dir() / testid, env=env)
    finally:
        client.http.close()
    data = {"testid": testid, "origin": p.origin, "entrance": p.entrance, "realm": target.realm, "namespace": target.namespace,
            "account": target.service_account.name, "tenant_id": target.service_account.tenant_id,
            "environment_id": target.service_account.environment_id, "auth": args.auth or "default",
            "dataset": dataset, "own_lists": p.own, "services": p.services, "rates": p.rates, "skipped": p.skipped,
            "markers": [{"key": e.key, "url": e.variants[0].url, "accept": e.accept_text(), "identity": e.identity}
                        for s in p.services for e in p.markers[s]],
            "burst": burst, "analysis": None}
    sent = ", ".join(f"{s} {v['requests']}" for s, v in burst["sent"].items())
    print(f"\nMarker sent: {burst['start_utc']} .. {burst['end_utc']} ({sent} requests"
          + (f"; dropped after the verification pass: {', '.join(burst['dropped_markers'])}" if burst["dropped_markers"] else "")
          + ")")
    path = report.write(testid, routecheck.KIND, target, live=True, summary_text="marker sent; analysis pending", data=data,
                        ok=None, next_step=f"rtpe-qa route-check --analyze {testid} --record")
    return _route_check_finish(data, path.with_suffix(".json"), env, args.record)


def _whoami(args, env) -> int:
    from . import executors, identity

    target = executors.suite_target("health", args.realm, namespace=args.namespace, service_account=args.service_account,
                                    cloud=args.cloud, env=env)
    print(target.describe())
    live = _is_live(args, env)
    from .cli import live_gate

    live_gate(target, live)
    http = Http(dry_run=not live)
    client = GenericClient(target, http, TokenProvider(target, http, dry_run=not live, env=env))  # reads only
    if not live:
        print(f"\nDRY_RUN: nothing was sent (not even a token request). Planned: {identity.plan(client).describe()}")
        print("Re-run with --live to send it.")
        return 0
    try:
        seen = identity.read(client)
    finally:
        http.close()
    verdict, lines = identity.compare(target, seen)
    text = "\n".join([f"{k:<17}: {seen.get(k)}" for k in identity.FIELDS] + ["", *lines, "", f"verdict: {verdict}",
                                                                             f"source: {identity.SOURCE}"])
    print("\n" + text)
    _report("whoami", client, live, args.testid or new_run_tag(), text, {"identity": seen, "verdict": verdict,
                                                                         "source": identity.SOURCE}, verdict != "mismatch",
            "record the ids (with source and date) in catalog/service-accounts.yaml" if verdict == "not cataloged" else "")
    return 1 if verdict == "mismatch" else 0


def _approved_cleanup(args, env) -> int:
    from . import approved, report

    if args.standing:
        if args.approval or not (args.run_tag and args.object):
            raise GuardError("--standing takes --run-tag and --object (the exact name that run's report records), not an approval id.")
        e = approved.standing_entry(args.run_tag, args.object)
    else:
        if not args.approval or args.run_tag or args.object:
            raise GuardError("Name an approval id of catalog/approved-cleanups.yaml, or use --standing --run-tag <tag> --object <name>.")
        e = approved.entry(args.approval)
    target = resolve_target(args.realm, suite=e["suite"], namespace=args.namespace,
                            service_account=args.service_account or e["service_account"], cloud=args.cloud, env=env)
    print(target.describe())
    evidence = approved.check_target(e, target)
    live = _is_live(args, env)
    from .cli import live_gate

    live_gate(target, live)
    http = Http(dry_run=not live)
    client = GenericClient(target, http, TokenProvider(target, http, dry_run=not live, env=env),
                           guard=DataGuard.approved_cleanup(e["run_tag"], [e["object"]]))
    ev = evidence["ledger"]
    print(f"approval         : {e['id']} ({e['approved_by']})")
    print(f"object           : {e['object']} (created by run {e['run_tag']})")
    answered = (f"answered {ev['status']}" if ev["status"] is not None
                else f"got no answer ({ev.get('unanswered') or 'no HTTP answer'}; covered only by the user's explicit approval)")
    print(f"ledger           : {ev['report']}: step {ev['step']} ({ev['call']}) {answered}; its cleanup "
          f"{ev['cleanup']['call']} answered {ev['cleanup']['status'] or 'nothing'}")
    if ev.get("own_route"):
        print(f"own route        : {ev['delete']['call']} ({ev['own_route']})")
    print(f"leftover report  : {evidence['leftovers']}\n")
    steps = approved.plan(e, client)
    if not live:
        print("DRY_RUN: nothing was sent. Planned, each sent once and never retried (no DELETE if the read says 404):")
        for label, p in steps:
            print(f"  {label:<14} {p.describe()}")
        print("\nRe-run with --live to send them.")
        return 0
    try:
        ok, rows, note = approved.run(e, client, steps)
    finally:
        http.close()
    text = approved.summarize(e, rows, ok, note)
    print(text)
    testid = args.testid or new_run_tag()
    path = report.write(testid, "approved-cleanup", target, live=True, summary_text=text,
                        data={"approval": {k: v for k, v in e.items() if k != "executed"}, "evidence": evidence,
                              "requests": rows, "result": "pass" if ok else "fail", "note": note},
                        ok=ok, next_step="nothing else" if ok else
                        "report the finding; the object stays and gets no further attempt (user decision 2026-11-27)")
    print(f"\nReport: {path}")
    print(f"Recorded in {approved.record_execution(e, testid, rows, ok, note)}: {e['object']} gets no further attempt.")
    return 0 if ok else 1


def _verified(args) -> int:
    from . import verified

    if args.record is not None:
        for testid in args.record:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", testid):
                raise GuardError(f"Invalid test id {testid!r}.")
        path, n = verified.write(args.record or None)
        print(f"recorded {n} live reports into {path}")
        print("Next: `rtpe-qa matrix --write` (the matrix shows the verified-live results).")
    print(verified.summary(verified.load()))
    return 0


def _leftovers(args, env) -> int:
    from . import executors, leftovers
    from .protected import RUN_TAG_RE

    if args.run_tag and not RUN_TAG_RE.fullmatch(args.run_tag):
        raise GuardError(f"Invalid run tag {args.run_tag!r}: expected QA<yyyymmddHHMM><4 chars>.")
    target = executors.suite_target("health", args.realm, namespace=args.namespace, service_account=args.service_account,
                                    cloud=args.cloud, env=env)
    live = _is_live(args, env)
    http = Http(dry_run=not live)
    client = GenericClient(target, http, TokenProvider(target, http, dry_run=not live, env=env))  # no guard: reads only
    print(target.describe())
    from .cli import live_gate

    live_gate(target, live)
    tag = None if args.any_tag else args.run_tag
    if not live:
        planned = leftovers.plan(client, tag, args.service)
        print(f"\nDRY_RUN: nothing was sent. {len(planned)} GETs planned (read-only):")
        for p, kind in planned:
            print(f"  {kind:<5} GET {p.url}")
        return 0
    try:
        checks = leftovers.run(client, tag, args.service)
    finally:
        http.close()
    every = {s for c in checks for s in c.found}
    accepted = leftovers.accepted(tag, every, account=target.service_account.name, realm=target.realm)
    text = leftovers.summarize(checks, tag, accepted)
    print(text)
    found = bool(every - set(accepted))
    unsure = any(c.verdict in ("unknown", "error") for c in checks)
    testid = getattr(args, "testid", None) or (args.run_tag or new_run_tag())
    _report("leftovers", client, live, testid, text, checks, not found,
            "objects found are left in place; deleting them needs the user's approval of that specific cleanup")
    return 1 if found else (3 if unsure else 0)


def _k6_legacy(args, env) -> int:
    from . import executors, legacy

    if args.list:
        print(legacy.format_list())
        return 0
    if not args.items or not args.realm:
        raise GuardError("Give one or more scripts or flows and --realm (or --list).")
    names = legacy.resolve_names(args.items)
    dataset = legacy.sequence_dataset(names)
    target = executors.suite_target(legacy.sequence_suite(names), args.realm, namespace=args.namespace,
                                    service_account=args.service_account, cloud=args.cloud, dataset=dataset, env=env)
    print(target.describe())
    print(f"dataset          : {dataset or '-'}" + (" (read-only)" if dataset else ""))
    plan = legacy.plan(target, args.items, run_tag=args.run_tag, extra=parse_kv(args.env))
    print()
    print(plan.describe())
    long_items = [p.label for p in plan.steps + plan.cleanups if p.long]
    if long_items:
        print(f"\nnote             : {longrun.note(None, allow_long=args.allow_long)} [{', '.join(long_items)}]")
    if not _is_live(args, env):
        print("\nDRY_RUN: k6 was not started. Re-run with --live (key path only from PRIVATE_KEY_PATH; tokens requested at run time).")
        return 0
    from .cli import live_gate

    live_gate(target, True)
    if long_items:  # before any token request or step, so a cleanup is never blocked after its creator ran
        longrun.check(None, allow_long=args.allow_long, what="k6-legacy " + ", ".join(long_items))
    http = Http(dry_run=False)
    try:
        tokens = TokenProvider(target, http, dry_run=False, env=env)
        return legacy.run(plan, env, token_for=tokens.token, allow_long=args.allow_long)
    finally:
        http.close()


def _inventory(args) -> int:
    from pathlib import Path

    from . import inventory

    if args.local_k6:
        data = inventory.write_local(Path(args.local_k6))
        for folder, s in data["summary"].items():
            print(f"{folder:<45} {s['scripts']:>3} scripts {s['operations']:>3} operations, {s['covered_by_tools']:>3} also sent by tools")
        print(f"\n{len(data['entries'])} entry scripts; {len(data['skipped_sensitive'])} sensitive-looking files never read. "
              "Written to catalog/local-k6.yaml.")
        return 0
    if args.refresh:
        print(inventory.format_summary(inventory.refresh()))
        print("Snapshot written to catalog/suite-routes.yaml. Regenerate the matrix: rtpe-qa matrix --write")
        return 0
    if args.check:
        problems = inventory.check()
        print("\n".join(problems) if problems else "catalog/suite-routes.yaml matches the sources.")
        return 1 if problems else 0
    print(inventory.format_summary(inventory.snapshot()))
    return 0


def _matrix(args) -> int:
    from . import coverage

    if args.write:
        if args.service:
            raise GuardError("--write regenerates the full matrix: do not combine it with --service.")
        for path in coverage.write_matrix():
            print(f"written {path}")
        return 0
    m = coverage.build_matrix(args.service)
    if args.json:
        print(coverage.matrix_json(m), end="")
        return 0
    if args.executors:
        for aid, a in m["assets"].items():
            status = f"BLOCKED: {a['blocked']}" if a["blocked"] else ("cleanup" if a["role"] == "cleanup" else "")
            print(f"{aid:<78} {','.join(a['types']) or '-':<36} {a['operations']:>3} ops  {status}")
        return 0
    print(coverage.format_matrix_summary(m))
    print("\nMain gaps:")
    for gap in m["gaps"]:
        print(f"  - {gap}")
    return 0


def _components(args) -> int:
    from . import manifests

    if args.validate:
        problems = manifests.validate()
        print("\n".join(problems) if problems else f"{len(manifests.load_all())} component manifests are valid.")
        return 1 if problems else 0
    print(manifests.format_list())
    return 0


def _test(args, env) -> int:
    from . import cli, planner
    from .tools import tenancy

    plan = planner.plan_test(service=args.service, test_type=args.type, realm=args.realm, operation_id=args.operation,
                             path=args.path, namespace=args.namespace, service_account=args.service_account, cloud=args.cloud,
                             dataset=args.dataset, run_tag=args.run_tag, executor=args.executor, env=env,
                             approval=args.approval)
    print(planner.format_plan(plan))
    if plan.chosen is None:
        return 2
    steps = plan.cover if plan.service_wide else [plan.chosen]
    if not _is_live(args, env):
        long = [s.asset.id for s in steps if s.long]
        print("\nDRY_RUN: nothing was sent and nothing was started. Re-run with --live to run the command above."
              + (f" {', '.join(long)} is long: a live run also needs {longrun.FLAG}, only when the user explicitly asks for "
                 f"a long test ({longrun.DECISION})." if long and not args.allow_long else ""))
        return 0
    for step in steps:
        if step.account_choice and not args.service_account:
            raise GuardError(f"{step.asset.id}: more than one service account is valid; choose one with --service-account "
                             "before a live run.")
    for step in steps:  # every step's approval, before any of them runs (the gate refuses again in each command)
        if step.target is not None and step.argv[0] != "ui":  # the browser suite signs in as the user
            problem = tenancy.approval_problem(step.target.service_account.name, step.target.realm,
                                               tenancy.Grant(planner.use_of(step.argv) or "test", args.approval))
            if problem:
                raise tenancy.PolicyError(f"{step.asset.id} (rtpe-qa {' '.join(step.argv)}): {problem}")
    for step in steps:  # every step, before any of them runs (user decision 2026-11-28: no long tests)
        if step.long:
            limit = longrun.limit_for(step.target.service_account.name) if step.target else longrun.LIMIT_S
            longrun.check(step.duration_s, allow_long=args.allow_long, what=f"{step.asset.id} (rtpe-qa {' '.join(step.argv)})",
                          limit_s=limit)
        if step.target is not None and step.argv and step.argv[0] in longrun.COMMANDS:  # a live load: not in a busy window
            from . import quiet

            quiet.check(step.target, [plan.service] if plan.service else [], float(step.duration_s or 0),
                        f"{step.asset.id} (rtpe-qa {' '.join(step.argv)})")
    worst = 0
    for step in steps:
        argv = step.argv + ["--live"] + ([longrun.FLAG] if step.long and args.allow_long and step.argv[0] in longrun.COMMANDS else [])
        print(f"\nRunning: rtpe-qa {' '.join(argv)}\n")
        worst = max(worst, cli.main(argv, env))
    return worst


def _sweep(args, env) -> int:
    from . import sweep

    client, live, testid = _client(args, env, suite="health" if not args.fixture else "functional")
    print(client.target.describe())
    resolver = sweep.Resolver(client.target, sweep.fetcher(client) if live else None)
    if args.fixture:
        return _sweep_fixture(args, client, live, testid, resolver)
    if not live:
        planned = sweep.plan(client, resolver, args.service, operation=args.operation, smoke=args.smoke)
        sent = [p for p in planned if p[1] is not None]
        print(f"\nDRY_RUN: nothing was sent. {len(sent)} reads planned, {len(planned) - len(sent)} skipped.")
        for op, p, reason in planned:
            print(f"  {op.method + ' ' + p.url if p else 'skip':<110} {op.key}" + (f"  ({reason})" if reason else ""))
        print("\nRe-run with --live to send them (read-only).")
        return 0
    results = sweep.run(client, resolver, args.service, pause_s=args.pause, operation=args.operation, smoke=args.smoke)
    client.http.close()
    text = sweep.summarize(results)
    print(text)
    bad = [r for r in results if r.verdict in ("server", "error")]
    _report("sweep-smoke" if args.smoke else "sweep", client, live, testid, text, results, not bad,
            "triage the server errors first, then add drift/contract differences to catalog/verified-behavior.yaml")
    return 1 if bad else 0


def _sweep_fixture(args, client, live: bool, testid: str, resolver) -> int:
    """The sweep over a run-owned fixture (catalog/load-reads.yaml `<fixture>`): created before the GETs (recipe runner:
    DataGuard, ledger, run report), the GETs read its objects, its cleanups run after them in reverse order (always)."""
    from . import readload, recipe as rec, sweep

    own = readload.model().get(args.fixture)
    if not isinstance(own, dict) or not own.get("steps"):
        raise GuardError(f"No run-owned fixture {args.fixture!r} in catalog/load-reads.yaml.")
    recipe = {"name": f"sweepfix-{args.fixture}", "suite": "functional", "writes": True, "keep_going": False, "contract": False,
              "description": f"run-owned fixture of the contract sweep ({args.fixture}): created before the GETs, deleted after them",
              "vars": dict(own.get("vars") or {}), "steps": [{**s, "critical": True} for s in own.get("steps") or []]}
    run_ = rec.RecipeRun(recipe, client, resolver, live)
    out: dict[str, Any] = {"results": [], "planned": []}

    def between(completed: bool) -> None:
        if not completed:
            return
        resolver.extra = {k: run_.render(v) for k, v in (own.get("bind") or {}).items()}
        resolver.extra_by_service = {s: {k: run_.render(v) for k, v in b.items()}
                                     for s, b in (own.get("bind_by_service") or {}).items()}
        if live:
            out["results"] = sweep.run(client, resolver, args.service, pause_s=args.pause, operation=args.operation)
        else:
            out["planned"] = sweep.plan(client, resolver, args.service, operation=args.operation)

    try:
        run_.run(between)
    finally:
        client.http.close()
    fix_text = rec.summarize(run_)
    print(fix_text)
    if not live:
        sent = [p for p in out["planned"] if p[1] is not None]
        print(f"\nDRY_RUN: nothing was sent. Fixture of {len(recipe['steps'])} steps, then {len(sent)} GETs planned, "
              f"{len(out['planned']) - len(sent)} skipped.")
        for op, p, reason in out["planned"]:
            print(f"  {'GET ' + p.url if p else 'skip':<110} {op.key}" + (f"  ({reason})" if reason else ""))
        return 0 if rec.passed(run_) else 2
    _report(f"recipe-{recipe['name']}", client, live, testid, fix_text, run_.results, rec.passed(run_),
            "if a cleanup failed, the objects named with this run's tag remain: rtpe-qa leftovers")
    if not out["results"]:
        print("\nThe fixture did not complete: no GET was sent.")
        return 1
    text = sweep.summarize(out["results"])
    print(text)
    bad = [r for r in out["results"] if r.verdict in ("server", "error")]
    _report("sweep", client, live, testid, text, out["results"], not bad,
            "triage the server errors first, then add drift/contract differences to catalog/verified-behavior.yaml")
    print(f"\nNext (read-only): rtpe-qa leftovers --run-tag {client.guard.run_tag} --realm {args.realm}"
          + (f" --service-account {args.service_account}" if args.service_account else "") + " --live")
    return 1 if bad or not rec.passed(run_) else 0


def _recipe(args, env) -> int:
    from . import recipe as rec
    from .sweep import Resolver

    if args.recipe_cmd == "list":
        for r in rec.list_recipes():
            print(f"{r['file']:<28} suite={r['suite']:<11} dataset={r['dataset'] or '-':<9} writes={bool(r['writes'])!s:<5} "
                  + (f"BLOCKED: {r['blocked'][:80]}" if r.get("blocked") else (r['description'] or '').strip()[:90]))
        return 0
    if args.recipe_cmd == "generate":
        from . import lifecycle

        problems = lifecycle.write(check=args.check)
        print(lifecycle.summary(lifecycle.build_all()))
        if args.check:
            print("\n" + ("\n".join(problems) + "\nRun `rtpe-qa recipe generate`." if problems else "Generated recipes are up to date."))
            return 1 if problems else 0
        print("\n" + ("\n".join(f"written: {p}" for p in problems) if problems else "Generated recipes were already up to date."))
        print("Next: `rtpe-qa matrix --write` (the matrix counts the generated recipes).")
        return 0
    data = rec.load_recipe(args.name)
    if data.get("blocked") and not data.get("unblocked_for") and _is_live(args, env):
        raise GuardError(f"Recipe {data['name']} is blocked: {data['blocked']}")
    if data.get("writes") and args.run_tag:
        raise GuardError(f"Recipe {data['name']} writes data: it always runs with the run tag it creates. --run-tag (an "
                         "earlier run's tag) is only for read-only recipes: objects of earlier runs are existing data.")
    client, live, testid = _client(args, env, suite=data["suite"], dataset=rec.dataset_for(data, args.service_account),
                                   tag=args.run_tag)
    print(client.target.describe())
    print(f"run tag          : {client.guard.run_tag}\n")
    reason = rec.blocked_for(data, client.target.service_account.name, client.target.realm)
    if reason:
        if live:  # before any request (the token included)
            raise GuardError(f"Recipe {data['name']} is blocked: {reason}")
        print(f"BLOCKED (never sent live): {reason}\n")
    elif data.get("blocked"):
        print(f"UNBLOCKED for {client.target.service_account.name} in {client.target.realm}: {rec.unblocked_note(data)}\n")
    gap = rec.account_gap(data, client.target.service_account)
    if gap:
        if live:
            raise GuardError(f"Recipe {data['name']}: {gap}.")
        print(f"ACCOUNT GAP (refused live): {gap}\n")
    from .sweep import fetcher

    run_ = rec.RecipeRun(data, client, Resolver(client.target, fetcher(client) if live else None), live)
    try:
        run_.run()
    finally:
        client.http.close()
    text = rec.summarize(run_)
    print(text)
    if not live:
        print("\nDRY_RUN: nothing was sent; every step passed the guards." if rec.passed(run_) else "\nDRY_RUN: a step was refused (see above).")
        return 0 if rec.passed(run_) else 2
    ok = rec.passed(run_)
    _report(f"recipe-{data['name']}", client, live, testid, text, run_.results, ok,
            "if a cleanup failed, the objects named with this run's tag remain: report them (rtpe-qa leftovers); "
            "they are deleted only with the user's approval of that specific cleanup")
    return 0 if ok else 1


def _security(args, env) -> int:
    from . import security

    if (args.service or args.operation or args.retry_from or args.match) and not args.operations:
        raise GuardError("--service/--operation/--retry-from/--match select operations for --operations (per-operation auth probes).")
    client, live, testid = _client(args, env, suite="health")
    print(client.target.describe())
    if client.target.tier != "safe":
        raise GuardError("Security checks run only in safe realms (qa1, qa2).")
    if args.operations:
        return _security_operations(args, client, live, testid)
    if not live:
        print("\nDRY_RUN: nothing was sent. Planned checks (all read-only):")
        for line in security.build_plan(client.target):
            print(f"  {line}")
        print("\nRe-run with --live to send them.")
        return 0
    findings = security.run(client.target, client.http, client.tokens,
                            other_tokens=security.other_account_provider(client.target, client.http, env))
    client.http.close()
    text = security.summarize(findings)
    print(text)
    fails = [f for f in findings if f.verdict == "fail"]
    _report("security", client, live, testid, text, findings, not fails, "open a ticket for every FAIL; review the warnings")
    return 1 if fails else 0


def _not_passed(testid: str) -> set[str]:
    """Operation keys with at least one non-pass finding in runs/<testid>/security-operations.json."""
    from .report import runs_dir

    if not re.fullmatch(r"[A-Za-z0-9_-]+", testid or ""):
        raise GuardError(f"--retry-from: invalid test id {testid!r}.")
    path = runs_dir() / testid / "security-operations.json"
    if not path.is_file():
        raise GuardError(f"--retry-from: no report {path}.")
    data = json.loads(path.read_text(encoding="utf-8")).get("data") or []
    return {f["service"] for f in data if f.get("verdict") != "pass"}


def _security_operations(args, client: GenericClient, live: bool, testid: str) -> int:
    from collections import Counter

    from . import security

    print(f"run tag          : {client.guard.run_tag}\n")
    only = _not_passed(args.retry_from) if args.retry_from else None
    if only is not None:
        print(f"retry            : {len(only)} operations that did not pass in {args.retry_from}\n")
    if args.match:
        try:
            pattern = re.compile(args.match)
        except re.error as exc:
            raise GuardError(f"--match: invalid regex {args.match!r} ({exc}).") from None
        matched = {op.key for op in security.probe_operations(args.service, args.operation) if pattern.search(op.operation_id)}
        only = matched if only is None else only & matched
        print(f"match            : {len(only)} operations whose operationId matches {args.match!r}\n")
    if not live:
        planned = [p for p in security.plan_operation_probes(client, args.service, args.operation)
                   if only is None or p[0].key in only]
        ok = [p for p in planned if p[1] is not None]
        by_kind = Counter(p.kind for _, p, _ in ok)
        print(f"DRY_RUN: nothing was sent. {len(ok)} operations x {len(security.AUTH_PROBES)} probes "
              f"({', '.join(security.AUTH_PROBES)}); {by_kind['read']} reads, {by_kind['write']} writes, {by_kind['delete']} deletes.")
        print("No probe carries a valid token; names carry the run tag and ids are the run's probe UUID (never an existing object).")
        for op, p, reason in planned:
            if p is None:
                print(f"  refused  {op.key}: {reason}")
        for service, n in sorted(Counter(op.service for op, p, _ in ok).items()):
            print(f"  {service:<11}{n:>4} operations")
        if args.operation or args.match:
            for _, p, _ in ok:
                print(f"  {p.describe()}")
        print("\nRe-run with --live to send them.")
        return 0 if len(ok) == len(planned) else 2
    findings = security.run_operation_probes(client.target, client, client.tokens, args.service, args.operation,
                                             pause_s=args.pause, only=only)
    client.http.close()
    text = security.summarize_operations(findings)
    print(text)
    fails = [f for f in findings if f.verdict == "fail"]
    _report("security-operations", client, live, testid, text, findings, not fails,
            "open a ticket for every FAIL; a 2xx on a write is critical: run `rtpe-qa leftovers --run-tag "
            f"{client.guard.run_tag}` (read-only) and report what it finds; delete nothing without the user's approval")
    return 1 if fails else 0


def _load_dataset(args, service: str | None = None) -> str:
    """Dataset of a generated read workload: --dataset, else the explicitly chosen account's (the first it holds that
    covers the service), else the first of the model."""
    from . import readload
    from .target import load_service_accounts

    known = list(readload.model()["datasets"])
    if getattr(args, "dataset", None):
        if args.dataset not in known:
            raise GuardError(f"No read-load model for dataset {args.dataset!r} (catalog/load-reads.yaml). Known: {', '.join(known)}.")
        return args.dataset
    if args.service_account:
        account = next((a for a in load_service_accounts().values() if args.service_account in (a.name, a.id)), None)
        found = readload.dataset_for_account(account, service) if account is not None else None
        if found:
            return found
    return known[0]


def _load_workload(args) -> tuple[str | None, str | None, bool]:
    """(workload, dataset, generated) from --workload, --service (generated read workload) or the profile."""
    from . import load, readload

    workload = args.workload
    if getattr(args, "service", None):
        if workload:
            raise GuardError("--service and --workload exclude each other.")
        workload = readload.workload_name(args.service, _load_dataset(args, args.service))
        readload.parse(workload)  # validates the service
    workload = workload or load.profile(args.profile).get("workload")
    if not workload:
        return None, None, False
    spec = load.workload_spec(workload)
    return workload, spec.get("dataset"), bool(spec.get("generated"))


def _load_suite(profile_name: str, dataset: str | None, generated: bool) -> str:
    """Target suite of a load run: companyp-default runs as customer_like (company-p, user decision 2026-11-27), the EC
    tenant's lists as heavy (the EC pool)."""
    from . import readload

    if generated and dataset and readload.suite_of(dataset) in ("customer_like", "heavy"):
        return readload.suite_of(dataset)
    return "soak" if profile_name == "soak" else ("spike" if profile_name == "spike" else "load")


def _load_dry_run(plan, client: GenericClient, testid: str, prom_rw: str | None) -> None:
    from . import load, readload
    from .recipe import RecipeRun
    from .sweep import Resolver

    owned: list = []
    fixture_lines: list[str] = []
    if plan.fixture:
        run_ = RecipeRun(plan.fixture, client, Resolver(client.target), False)
        run_.run(lambda completed: owned.extend(e for e in readload.owned_endpoints(client, plan.service, plan.owned or {},
                                                                                    run_.render) if e.key not in plan.skip_keys))
        fixture_lines = [f"  {'~ cleanup' if r.cleanup else 'setup  '} {r.url}" + ("" if r.ok else f"  REFUSED: {r.detail}")
                         for r in run_.results]
    endpoints = list(plan.targets) + owned
    print(f"\nEndpoints ({len(endpoints)}): discovered values are read live before the load, then a verification pass sends "
          "every endpoint once; what does not answer as expected is not loaded.")
    for e in endpoints:
        v = e.variants[0]
        extra = (f"  [{len(e.variants)} variants]" if len(e.variants) > 1 else "") + \
                ("" if e.accept == readload.OK_2XX else f"  accepts {e.accept_text()}")
        print(f"  {e.source:<8} {e.key:<46} {v.operation.method} {v.url}{extra}")
    if plan.excluded:
        print(f"\nNot sent ({len(plan.excluded)}):")
        for key, reason in plan.excluded:
            print(f"  {key}: {reason}")
    if fixture_lines:
        print("\nRun-owned fixture (dry run): created before the load, deleted after it, never under load:")
        print("\n".join(fixture_lines))
    print("\nk6 (tokens through the environment, never shown; outputs under runs/<testid>/):")
    starts = plan.segment_starts()
    shown = list(range(len(plan.segments)))
    if len(shown) > 4:
        shown = shown[:2] + shown[-1:]
    for i in shown:
        cmd = load.k6_command(plan, targets_file=Path(f"runs/{testid}/targets.json"), summary_file=Path(f"runs/{testid}/summary-{i + 1}.json"),
                              segment=plan.segments[i], realm=client.target.realm, prom_rw=prom_rw, start_rps=starts[i])
        print(f"  [{i + 1}/{len(plan.segments)}] " + " ".join(cmd))
    if len(plan.segments) > 4:
        print(f"  ... {len(plan.segments) - 3} more, one k6 run each" + (" (gated before the next step)" if plan.gate_kind == "step" else ""))
    print("\nDRY_RUN: nothing was sent. Re-run with --live (the sanity profile first: 1 rps, 30 s).")


def _load(args, env) -> int:
    from . import load
    from . import recipe as rec
    from .report import runs_dir
    from .sweep import Resolver, Unresolved

    workload, dataset, generated = _load_workload(args)
    if args.record_baseline and args.profile != "baseline":
        raise GuardError("--record-baseline records a performance baseline: use it with --profile baseline.")
    client, live, testid = _client(args, env, suite=_load_suite(args.profile, dataset, generated), dataset=dataset)
    print(client.target.describe())
    plan = load.plan_load(client, args.profile, workload=workload, rate=args.rate, base=args.base, duration=args.duration,
                          testid=testid, allow_above_budget=args.allow_above_budget, p99_ms=args.p99_ms,
                          max_endpoints=args.max_endpoints, match=args.match)
    print()
    print(plan.describe())
    seconds = load.total_seconds(plan.stages)
    limit = longrun.limit_for(client.target.service_account.name)
    long_note = longrun.note(seconds, allow_long=args.allow_long, limit_s=limit)
    if long_note:
        print(f"note             : {long_note}")
    prom_rw = None
    if args.prom_rw:
        domain = "proscloud.com" if client.target.cloud == "proscloud" else "congacloud.com"
        prom_rw = f"https://prometheus.{client.target.realm}.{domain}/api/v1/write"
    if not live:
        _load_dry_run(plan, client, testid, prom_rw)
        return 0
    # before anything is sent: no discovery read, no token, no fixture, no k6 (user decision 2026-11-28)
    longrun.check(seconds, allow_long=args.allow_long, what=f"rtpe-qa load --profile {args.profile} ({plan.workload})",
                  limit_s=limit)
    quiet_http = Http(dry_run=False)  # Prometheus reads of the quiet check and the in-run watcher
    try:
        watch = _quiet_gate(client.target, plan.services, seconds, f"rtpe-qa load --profile {args.profile} ({plan.workload})",
                            env, quiet_http)
    except GuardError:
        quiet_http.close()
        raise

    def fetch(service: str, op_id: str, path: dict[str, str]) -> Any:
        res = client.call(client.plan(service, op_id, path=path), max_chars=200)
        if res.status != 200:
            raise Unresolved(f"{service}.{op_id} -> HTTP {res.status}")
        return res.data

    try:
        result = load.execute(plan, client, run_dir=runs_dir() / testid, env=env,
                              live_resolver=Resolver(client.target, fetch) if generated else None, prom_rw=prom_rw,
                              allow_long=args.allow_long, watch=watch)
    finally:
        client.http.close()
        quiet_http.close()
    ok = not result.problems
    passed = result.passed_rate() if plan.gate_kind == "step" else None
    lines = []
    if result.verification:
        bad = [r for r in result.verification if not r["ok"]]
        lines.append(f"Verification pass: {len(result.verification) - len(bad)}/{len(result.verification)} endpoints answered as expected"
                     + ("; not loaded:" if bad else "."))
        lines += [f"  {r['key']}: {r['status']} (expected {r['expected']}) {r['detail'][:150]}" for r in bad]
    lines.append(load.format_summaries(result.summaries))
    if passed:
        lines.append(f"Highest step that passed its gates: {passed:g} rps")
    verdicts = load.endpoint_verdicts(plan, result)
    for t in load.profile_types(plan.profile):
        got = [v.get(t) for v in verdicts.values()]
        judged = got.count("pass") + got.count("fail")
        lines.append(f"Verdicts ({t}): {got.count('pass')} pass, {got.count('fail')} fail"
                     + (f"; {len(result.endpoints) - judged} loaded endpoints without a {t} verdict"
                        + (" (fewer than min_samples samples)" if t == "performance" else "") if len(result.endpoints) > judged else ""))
    lines.append("Gates: PASS" if ok else "Gates: FAIL\n  " + "\n  ".join(result.problems))
    lines.append(f"\nCompare with the server side: rtpe-qa compare --realm {args.realm} --run {testid}")
    text = "\n".join(lines)
    print(text)
    if result.fixture_run is not None:
        _report(f"recipe-{plan.fixture['name']}", client, live, testid, rec.summarize(result.fixture_run), result.fixture_run.results,
                rec.passed(result.fixture_run), "if a cleanup failed, the objects named with this run's tag remain: rtpe-qa leftovers")
    if args.record_baseline:
        if ok and result.summaries:
            print(f"\nBaseline recorded: {load.record_baseline(plan, client.target, result.summaries[-1], testid)}")
        else:
            print("\nBaseline NOT recorded: the run did not pass its gates.")
    data = {"workload": plan.workload, "profile": plan.profile, "dataset": plan.dataset, "plan": plan.describe(), "passed_rate": passed,
            "endpoints": [{"key": e.key, "source": e.source, "accept": e.accept_text()} for e in result.endpoints],
            "excluded": [{"key": k, "reason": r} for k, r in plan.excluded], "verification": result.verification,
            "summaries": result.summaries, "fixture_completed": result.fixture_completed, "problems": result.problems,
            "verdicts": verdicts}
    _report(f"load-{args.profile}", client, live, testid, text, data, ok,
            "compare with the Prometheus baseline; if degraded, isolate by service and vary one factor")
    if plan.fixture:
        print(f"\nNext (read-only): rtpe-qa leftovers --run-tag {client.guard.run_tag} --service {plan.service} --realm {args.realm}"
              + (f" --service-account {args.service_account}" if args.service_account else "") + " --live")
    return 0 if ok else 1


LOAD_PLAN_PROFILES = ("baseline", "stepped", "spike", "soak")


def _load_plan(args, env) -> int:
    """Dry run of the read load of every service (or the chosen ones): endpoints, rates against the budget, durations
    and requests per profile, k6 presence (read-only check), what reaches Prometheus and when to run."""
    import shutil

    from . import load, readload

    dataset = _load_dataset(args)
    suite = _load_suite("baseline", dataset, True)
    from .target import ec_account

    if ec_account(args.service_account):
        suite = "heavy"
    target = resolve_target(args.realm, suite=suite, namespace=args.namespace, service_account=args.service_account,
                            dataset=dataset, cloud=args.cloud, env=env)
    http = Http(dry_run=True)
    client = GenericClient(target, http, TokenProvider(target, http, dry_run=True, env=env), guard=DataGuard(new_run_tag()))
    print(target.describe())
    chosen = args.service or readload.model()["services"]
    per_service = {s: _load_dataset(args, s) for s in chosen}
    used = {d: [s for s in chosen if per_service[s] == d] for d in dict.fromkeys(per_service.values())}
    print("dataset          : " + (dataset if len(used) == 1 else
                                   ", ".join(f"{d} ({', '.join(ss)})" for d, ss in used.items()))
          + " (read-only, catalog/datasets.yaml)")
    from . import routing

    sources = {routing.serving(target.realm, target.namespace, s, tenant=target.service_account.tenant_id,
                               environment=target.service_account.environment_id).text()
               for s in args.service or readload.model()["services"]}
    print("budgets from     : capacity of " + "; ".join(sorted(sources)) + " (catalog/capacity.yaml, catalog/serving.yaml)")
    profiles = args.profile or list(LOAD_PLAN_PROFILES)
    limit = longrun.limit_for(target.service_account.name)
    totals = {p: [0, 0] for p in profiles}
    print(f"\n{'service':<11} {'endpoints':<18} {'not sent':>8}  {'budget (p95 start / ceiling)':<29} "
          + "  ".join(f"{p:<34}" for p in profiles))
    for service in args.service or readload.model()["services"]:
        workload = readload.workload_name(service, per_service[service])
        try:
            plans = {p: load.plan_load(client, p, workload=workload, rate=None, base=None, duration=None, testid=client.guard.run_tag)
                     for p in profiles}
        except GuardError as exc:
            print(f"{service:<11} not planned: {exc}")
            continue
        first = next(iter(plans.values()))
        by_source: dict[str, int] = {}
        for t in first.targets:
            by_source[t.source] = by_source.get(t.source, 0) + 1
        counts = f"{first.endpoint_count} ({by_source.get('dataset', 0)}d/{by_source.get('negative', 0)}n/{first.owned_count}o)"
        budget = f"{first.budget_start:g} / {first.limit_rps:g} rps" if first.limit_rps is not None else "n/a"
        cells = []
        for p, plan in plans.items():
            secs, reqs = load.total_seconds(plan.stages), plan.requests_total()
            totals[p][0] += secs
            totals[p][1] += reqs
            rates = sorted({s["target"] for s in plan.stages})
            rate = f"{rates[0]:g}" if len(rates) == 1 else f"{rates[0]:g}->{rates[-1]:g}"
            cells.append(f"{rate + ' rps':<14} {load.human(secs) + ('*' if longrun.is_long(secs, limit) else ''):<9} {reqs:>9,}")
        print(f"{service:<11} {counts:<18} {len(first.excluded):>8}  {budget:<29} " + "  ".join(f"{c:<34}" for c in cells))
    print(f"{'total':<11} {'':<18} {'':>8}  {'(one service at a time)':<29} "
          + "  ".join(f"{'':<14} {load.human(totals[p][0]):<9} {totals[p][1]:>9,}".ljust(34) for p in profiles))
    print("\nendpoints: d = dataset (GETs and read-only POSTs), n = negative (expected error answer), o = run-owned fixture "
          "(created before the load, deleted after it). Not sent: known failures and endpoints the dataset cannot parameterize.")
    print(f"* longer than {limit // 60} min for {target.service_account.name}: a live run is refused unless the user "
          f"explicitly asks for a long test in that request ({longrun.FLAG}; {longrun.DECISION}).")
    k6 = shutil.which("k6")
    print(f"\nk6               : {k6 or 'NOT installed: live load cannot run (the agent never installs it)'}")
    print("Prometheus       : nothing is written by the agent (k6 runs without --prom-rw; results stay in runs/<testid>/). "
          "The services' own metrics record the traffic like any other client's.")
    window = readload.model().get("window") or {}
    from . import quiet

    for w in quiet.windows():
        print(f"busy (UTC)       : {w.text()}: a live load or route-check that could land there is refused")
    if window.get("proposal"):
        print(f"window           : {window['proposal']}")
    if dataset == "companyp-default" and window.get("companyp"):
        print(f"CompanyP         : {' '.join(str(window['companyp']).split())}")
    print("\nDRY_RUN: nothing was sent. Each line runs as: rtpe-qa load --service <service> --profile <profile> --realm "
          f"{args.realm}" + (f" --service-account {args.service_account}" if args.service_account else "") + " --live")
    return 0

def _suite(args, env) -> int:
    from . import executors

    if args.cmd == "k6-suite":
        steps, cleanups = executors.k6_sequence(args.scenario, run_tag=args.run_tag)
        order = ("heavy", "performance", "functional", "smoke", "health")
        suites = {executors.k6_scenario_suite(s) for s in steps + cleanups}
        suite = next(s for s in order if s in suites)
    else:
        pw_steps, pw_cleanups, pw_notes = executors.playwright_sequence(args.group, code=args.code)
        writes = catalog.load("executors")["playwright_runner"]["writes"]
        suite = "e2e" if any(writes[g] for g in pw_steps + pw_cleanups) else "smoke"
    target = executors.suite_target(suite, args.realm, namespace=args.namespace, service_account=args.service_account,
                                    cloud=args.cloud, env=env)
    live = _is_live(args, env)
    print(target.describe())
    from .cli import live_gate
    from .tools import tenancy

    live_gate(target, live)
    if args.cmd == "playwright":
        code = args.code or new_run_tag()
        extra = parse_kv(args.env)
        plans = [executors.playwright_plan(target, g, code=code, extra=extra) for g in pw_steps]
        cleanup_plans = [executors.playwright_plan(target, g, code=code, extra=extra) for g in pw_cleanups]
        print(f"CODE (run tag)   : {code}" + (" (an earlier run's: read-only groups only)" if args.code else " (new)"))
        for i, plan in enumerate(plans, 1):
            print(f"\nstep {i}: {pw_steps[i - 1]}\n{plan.describe()}")
        for i, plan in enumerate(cleanup_plans, 1):
            print(f"\ncleanup {i}: {pw_cleanups[i - 1]} (always runs, after the steps)\n{plan.describe()}")
        for note in pw_notes:
            print(f"  note: {note}")
        if not live:
            print("\nDRY_RUN: not started. Re-run with --live.")
            return 0
        worst = 0
        try:
            for plan in plans:
                code_ = executors.run(plan, env)
                worst = max(worst, code_)
                if code_ != 0:
                    break
        finally:
            for plan in cleanup_plans:
                worst = max(worst, executors.run(plan, env))
        return worst
    extra = parse_kv(args.env)
    tag, plans, cleanup_plans = executors.k6_plans(target, steps, cleanups, live=live, extra=extra, run_tag=args.run_tag)
    if tag:
        print(f"run tag          : {tag}" + (" (an earlier run's: read-only scenarios only)" if args.run_tag
                                             else " (new; RESOURCE_PREFIX of the data this run creates)"))
    for i, plan in enumerate(plans, 1):
        print(f"\nstep {i}: {steps[i - 1]}\n{plan.describe()}")
    for i, plan in enumerate(cleanup_plans, 1):
        print(f"\ncleanup {i}: {cleanups[i - 1]} (always runs, after the steps)\n{plan.describe()}")
    allow_long = bool(getattr(args, "allow_long", False))
    long_items = [p.label for p in plans + cleanup_plans if p.long]
    if long_items:
        print(f"\nnote             : {longrun.note(None, allow_long=allow_long)} [{', '.join(long_items)}]")
    if not live:
        print("\nDRY_RUN: not started (k6 runs its own DRY_RUN rehearsal with DRY_RUN=true). Re-run with --live.")
        if env.get("PRIVATE_KEY_PATH") and all(_has(p) for p in plans + cleanup_plans):
            problem = tenancy.approval_problem(target.service_account.name, target.realm)
            if problem:  # the key never reaches a child process for an account the user has not approved
                print(f"k6 rehearsal not started: {problem}")
                return 0
            return max(executors.run(p, env) for p in plans + cleanup_plans)
        return 0
    if long_items:  # before any step starts, so a cleanup is never blocked after its create ran
        longrun.check(None, allow_long=allow_long, what="k6-suite " + ", ".join(long_items))
    worst = 0
    rows: list[tuple[str, Any, int]] = []
    try:
        for name, plan in zip(steps, plans):
            code = executors.run(plan, env, allow_long=allow_long)
            rows.append((name, plan, code))
            worst = max(worst, code)
            if code != 0:
                break
    finally:
        for name, plan in zip(cleanups, cleanup_plans):
            code = executors.run(plan, env, allow_long=allow_long)
            rows.append((name, plan, code))
            worst = max(worst, code)
        if rows:
            _k6_report(target, tag, rows)
    return worst


def _k6_report(target, tag: str | None, rows: list[tuple[str, Any, int]]) -> None:
    """Run report of a live k6 suite run (runs/<id>/k6-suite.json|md): per scenario its exit code and k6's summary;
    for smoke scenarios the answers per operation from k6's own JSON points, which `rtpe-qa verified --record` keeps as
    the k6:<scenario> results."""
    from . import executors, report

    testid = tag or Path(rows[0][1].out_dir).parent.name
    data: dict[str, Any] = {"run_tag": tag, "scenarios": []}
    lines = []
    for name, plan, code in rows:
        entry: dict[str, Any] = {"scenario": name, "exit": code}
        summary = Path(plan.out_dir) / f"summary-{name}.json"
        if summary.is_file():
            metrics = json.loads(summary.read_text(encoding="utf-8")).get("metrics") or {}
            entry["checks"] = {k: (metrics.get("checks") or {}).get(k) for k in ("passes", "fails")}
            entry["counters"] = {k: m.get("count") for k, m in metrics.items()
                                 if k.endswith("_total") and isinstance(m, dict) and "count" in m}
        if plan.points and Path(plan.points).is_file():
            entry["operations"], entry["unmatched"] = executors.k6_operation_results(plan.points, target)
        data["scenarios"].append(entry)
        ops = entry.get("operations") or {}
        bad = [k for k, r in ops.items() if r["verdict"] == "fail"]
        absent = [k for k, r in ops.items() if r["verdict"] == "absent"]
        lines.append(f"k6 {name}: exit {code}" + (f", checks {entry['checks']['passes']} passed / {entry['checks']['fails']} failed"
                                                   if entry.get("checks") else "")
                     + (f", operations: {len(ops) - len(bad) - len(absent)} pass, {len(bad)} fail, {len(absent)} only 404 "
                        "before their create (no verdict)" if ops else ""))
        lines += [f"  fail {k}: last {ops[k]['last']} ({ops[k]['statuses']})" for k in bad]
        lines += [f"  no verdict {k}: {ops[k]['statuses']}" for k in absent]
    ok = all(code == 0 for _, _, code in rows) and all(r["verdict"] != "fail" for s in data["scenarios"]
                                                        for r in (s.get("operations") or {}).values())
    nxt = (f"rtpe-qa leftovers --run-tag {tag} --realm {target.alias or target.realm} --service-account "
           f"{target.service_account.name} --live (read-only, must be 0)" if tag else "")
    path = report.write(testid, "k6-suite", target, live=True, summary_text="\n".join(lines), data=data, ok=ok, next_step=nxt)
    print("\n" + "\n".join(lines) + f"\n\nReport: {path}")


def _has(plan) -> bool:
    """k6 and its script exist (the k6 DRY_RUN rehearsal runs from runs/<id>/outputs, created by executors.run)."""
    import shutil

    return shutil.which(plan.command[0]) is not None and Path(plan.command[-1]).exists()


def _compare(args, env) -> int:
    from . import observe
    from .observability.prometheus import for_realm
    from .target import canonical_realm

    realm = canonical_realm(args.realm)[0]
    prom_realm = observe.serving_realm(realm, args.prometheus, args.namespace)
    ns = observe.serving_namespace(realm, args.namespace, args.prometheus)
    services = args.service or ["conversion", "dimension", "evaluation", "lookup", "uom", "prontoui"]
    fmt = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M")  # noqa: E731
    if args.run:
        http = Http(dry_run=False)
        proms: dict[str, Any] = {}
        bad = False
        try:
            for testid in args.run:
                for window in observe.run_windows(testid):
                    key, run_ns = observe.run_serving(realm, window, args.prometheus)
                    prom = proms.setdefault(key, for_realm(key, http, env))
                    print(observe.serving_text(realm, key, window.namespace_kind, run_ns))
                    result = observe.compare_run(prom, key, window, shift=args.baseline_shift, ns=run_ns)
                    observe.write_run(result)
                    print(observe.format_run(result) + "\n")
                    bad = bad or bool(result.get("problems")) or str(result.get("verdict", "")).startswith("mismatch")
        finally:
            http.close()
        print("Written: runs/<testid>/compare-server.json|md (read-only queries; nothing was sent to the RTPE services).")
        return 1 if bad else 0
    if not args.baseline:
        print("compare: --baseline is required (or --run <testid> for a load run).", file=sys.stderr)
        return 2
    print(observe.serving_text(realm, prom_realm, args.namespace, ns))
    b0, b1 = observe.parse_window(args.baseline)
    c0, c1 = observe.parse_window(args.current)
    if args.urls:
        for label, (a, b) in (("baseline", (b0, b1)), ("current", (c0, c1))):
            pieces = observe.combined_queries(prom_realm, args.namespace, services, int(b - a))
            for i, q in enumerate(pieces, 1):
                print(f"{label} {i}/{len(pieces)} {fmt(a)}..{fmt(b)} UTC:\n{observe.query_url(prom_realm, q, b)}\n")
        print("Open each URL (Grafana/Prometheus session in your browser), save the JSON, then:\n"
              f"  rtpe-qa compare --realm {args.realm} --namespace {args.namespace} --baseline {args.baseline} --current {args.current} "
              "--baseline-json b1.json --baseline-json b2.json ... --current-json c1.json ...")
        return 0
    if args.baseline_json and args.current_json:
        load_all = lambda files: [json.loads(Path(f).read_text(encoding="utf-8")) for f in files]  # noqa: E731
        base = observe.parse_combined(load_all(args.baseline_json), services)
        cur = observe.parse_combined(load_all(args.current_json), services)
        rows = observe.compare(base, cur)
        print(observe.format_comparison(rows, baseline=f"{fmt(b0)}..{fmt(b1)}", current=f"{fmt(c0)}..{fmt(c1)}"))
        return 1 if any(r["problems"] for r in rows) else 0
    http = Http(dry_run=False)
    prom = for_realm(prom_realm, http, env)
    try:
        base = observe.collect(prom, prom_realm, args.namespace, services, b0, b1, step=args.step, ns=ns)
        cur = observe.collect(prom, prom_realm, args.namespace, services, c0, c1, step=args.step, ns=ns)
    finally:
        http.close()
    rows = observe.compare(base, cur)
    print(observe.format_comparison(rows, baseline=f"{fmt(b0)}..{fmt(b1)}", current=f"{fmt(c0)}..{fmt(c1)}"))
    return 1 if any(r["problems"] for r in rows) else 0


def _preflight(args, env) -> int:
    from . import preflight

    client, live, testid = _client(args, env, suite="health")
    print(client.target.describe())
    if not live:
        print(f"\nDRY_RUN: nothing was sent. Planned: {args.samples} GETs to the login host and to each of 6 services, "
              f"{args.control} control calls (evaluation /ping). Re-run with --live.")
        return 0
    verdict, stats = preflight.run(client, samples=args.samples, control_samples=args.control, cov_max=args.cov_max,
                                   datasets=bool(client.target.service_account.datasets))
    client.http.close()
    text = preflight.summarize(verdict, stats, args.cov_max)
    print(text)
    _report("preflight", client, live, testid, text, stats, verdict == "OK")
    return 0 if verdict == "OK" else 3
