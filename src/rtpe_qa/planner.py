"""`rtpe-qa test`: pick the best EXISTING executor for a service, an operation (or all of them) and a test type,
resolve realm, cloud, tenant, environment, service account and dataset through the catalogs, and print the exact
command. Nothing is sent: the plan only runs (through that command, with all its guards) with --live.

Rule 6 of CLAUDE.md: prefer an existing executor. Candidates come from the endpoint x test-type matrix
(rtpe_qa.coverage). Ranking: runnable on the requested target first, then the agent's own executors (full guards,
reports), then the modern k6 suite, the legacy k6 scripts and Playwright; for one operation, the most precise
executor (fewest other operations); for a whole service, the one that covers most of its operations.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Mapping

from . import capacity, catalog, coverage, executors, legacy, longrun, manifests, openapi, policy, readload
from .coverage import Asset
from .load import workload_spec as load_workload_spec
from .recipe import account_gap, blocked_for, dataset_for, load_recipe, recipe_datasets
from .target import GuardError, NeedsChoice, Target, ec_account, resolve_target

RANK = {"agent": 0, "recipe": 1, "load": 2, "k6": 3, "legacy": 4, "playwright": 5, "tool": 6}
LOAD_PROFILE = {"load": "stepped", "performance": "baseline", "soak": "soak", "spike": "spike", "stress": "breakpoint"}
DATASET_AGNOSTIC = ("health", "security", "security-operations", "probe-lookup", "sweep", "sweep-smoke")  # any account holding the dataset


@dataclass
class Choice:
    asset: Asset
    argv: list[str]
    covers: int
    target: Target | None = None
    dataset: str | None = None
    problem: str | None = None  # why it cannot run on this target
    account_choice: list[str] = field(default_factory=list)  # valid accounts when the user must choose
    underlying: str = ""
    notes: list[str] = field(default_factory=list)
    long: bool = False  # a live load-type run longer than 10 min (or of unknown duration): needs --allow-long (rtpe_qa.longrun)
    duration_s: float | None = None  # planned duration of a load run (None: not a load run, or set by an external script)


@dataclass
class TestPlan:
    service: str
    test_type: str
    column: str
    operations: list[openapi.Operation]
    service_wide: bool
    chosen: Choice | None
    alternatives: list[Choice]
    unusable: list[Choice]
    blocked: list[Asset]
    components: list[str]
    suggestions: list[str]
    uncovered: list[openapi.Operation]
    cover: list[Choice] = field(default_factory=list)  # service-wide: executors that together cover every coverable operation
    excluded: list[openapi.Operation] = field(default_factory=list)  # excluded by rule (rtpe_qa.policy): never planned


def resolve_operations(service: str, operation_id: str | None = None, path: str | None = None) -> list[openapi.Operation]:
    """The operations of a request: one (by operationId or 'METHOD /path') or every operation of the service."""
    if service not in {o.service for o in openapi.load_operations()}:
        raise GuardError(f"Unknown service {service!r}. Known: conversion, dimension, evaluation, lookup, prontoui, uom.")
    if operation_id and path:
        raise GuardError("Use --operation or --path, not both.")
    if operation_id:
        return [openapi.find(service, operation_id)]
    if path:
        m = re.fullmatch(r"\s*(GET|POST|PUT|PATCH|DELETE|HEAD)\s+(\S+)\s*", path, re.I)
        if not m:
            raise GuardError(f"--path must look like 'GET /table/name/{{table-name}}' (method and route), got {path!r}.")
        method, route = m.group(1).upper(), m.group(2)
        route = route.split("/api", 1)[1] if route.startswith(("http://", "https://")) and "/api" in route else route
        route = route.removeprefix("/api") if route.startswith("/api/") else route
        for op in openapi.load_operations():
            if op.service == service and op.method == method and op.path == route:
                return [op]
        op = openapi.match_concrete(service, method, route)
        if op is None:
            raise GuardError(f"No {service} operation matches {method} {route} (see `rtpe-qa ops --service {service}`).")
        return [op]
    return [o for o in openapi.load_operations() if o.service == service]


def candidates(keys: set[str], test_type: str) -> list[Asset]:
    return [a for a in coverage.assets() if test_type in a.types and a.ops & keys]


def _switches_account(asset: Asset, service_account: str | None) -> bool:
    """A recipe blocked by a finding that runs only with its `unblocked_for` accounts (or a k6 scenario that creates
    currencies) moves the plan off the default account (rule 7): it comes after every executor that runs on the
    requested account."""
    if service_account:
        return False
    if asset.kind == "k6":
        return bool(_k6_currency_scenarios(_k6_items(asset)))
    if asset.kind == "load" and asset.dataset and (readload.model()["datasets"].get(asset.dataset) or {}).get("accounts"):
        return _other_dataset(asset)  # a read workload of the EC tenant's lists runs only with an EC account
    if asset.kind != "recipe":
        return False
    data = load_recipe(asset.id.split(":", 1)[1])
    return bool(data.get("blocked") and data.get("unblocked_for"))


def _k6_currency_scenarios(items: list[str]) -> list[str]:
    known = catalog.load("executors")["k6_modern_runner"]["scenarios"]
    return [s for s in items if (known.get(s) or {}).get("creates_currencies")]


# ----------------------------------------------------------------------------- per executor: command and target


def _target_argv(ctx: dict, *, account: str | None = None, command: str | None = None) -> list[str]:
    argv = ["--realm", ctx["realm"], "--namespace", ctx["namespace"]]
    account = ctx.get("service_account") or account
    if account:
        argv += ["--service-account", account]
    if ctx.get("approval") and command != "ui":  # the browser suite signs in as the user, never as the account
        argv += ["--approval", ctx["approval"]]
    if ctx.get("cloud"):
        argv += ["--cloud", ctx["cloud"]]
    return argv


def _no_approval_needed(accounts: list[str], what: str) -> str:
    """The first account of a catalog list that needs no approval before every use: a plan never picks the others by
    itself (user decision 2026-11-28); with none left, the plan says the user's approval is needed."""
    from .target import approval_needed, needs_approval

    free = [a for a in accounts if not needs_approval(a)]
    if not free:
        raise GuardError(approval_needed(accounts, what))
    return free[0]


def _load_rates(ctx: dict, asset: Asset, test_type: str, generated: bool = False) -> list[str]:
    if generated:
        return []  # rtpe-qa load derives them from the budget (catalog/load-reads.yaml, catalog/load-profiles.yaml)
    services = sorted({k.split(".")[0] for k in asset.ops})
    try:  # the capacity of the cluster that serves the entrance (rtpe_qa.routing)
        budgets = [capacity.budget(ctx["target_realm"], s, ctx["namespace"], tenant=ctx.get("tenant"),
                                   environment=ctx.get("environment")) for s in services]
        start = min(b.start_rps for b in budgets)
        ceiling = min(b.ceiling_rps for b in budgets)
    except (GuardError, ValueError):
        start, ceiling = 1.0, 5.0
    start = round(max(1.0, min(start, ceiling)), 1)
    if test_type == "performance":
        return ["--rate", str(start)]
    if test_type == "soak":
        return ["--rate", str(start), "--duration", "4h"]
    if test_type == "spike":
        return ["--rate", str(round(min(ceiling, max(2 * start, start + 1)), 1)), "--base", str(start)]
    return []


def _legacy_items(asset: Asset, ctx: dict) -> list[str]:
    """What to run for a legacy script: a cleanup script runs with its creator (same invocation, same new CODE); a
    script that uses data created with the same CODE runs inside a flow, unless it only reads an earlier run's data."""
    name = asset.id.removeprefix("legacy:")
    known = legacy.scripts()
    script = known[name]
    wanted = {name}
    if script.role == "cleanup":
        wanted = {n for n, s in known.items() if s.cleanup == name} or {name}
    if script.role == "cleanup" or (script.code == "reads" and (script.writes or not ctx.get("run_tag"))):
        for flow, steps in legacy.flows().items():
            if wanted & set(steps):
                return [flow]
        if script.role == "cleanup":
            return sorted(wanted)
    return [name]


def _k6_items(asset: Asset) -> list[str]:
    name = asset.id.removeprefix("k6:")
    sc = catalog.load("executors")["k6_modern_runner"]["scenarios"][name]
    if sc.get("role") == "cleanup":  # a delete scenario is planned with its create
        for other, conf in catalog.load("executors")["k6_modern_runner"]["scenarios"].items():
            if conf.get("cleanup") == name:
                return [other]
    return [name]


def build_choice(asset: Asset, ctx: dict, test_type: str, keys: set[str], env: Mapping[str, str]) -> Choice:
    """Command and target of one executor for this request (never sends anything)."""
    choice = Choice(asset, [], len(asset.ops & keys))
    kind, name = asset.kind, asset.id.split(":", 1)[-1]
    dataset = ctx.get("dataset")
    if ctx.get("run_tag") and asset.writes:
        choice.problem = ("writes or deletes data, so it always runs with the run tag it creates; --run-tag (an earlier "
                          "run's) only selects data to read (user decision 2026-11-27).")
        return choice
    if dataset and asset.id not in DATASET_AGNOSTIC and not asset.reads_dataset(dataset):
        choice.problem = f"does not read {dataset} (it uses {' or '.join(asset.datasets) or asset.dataset or 'its own data'})."
        return choice
    try:
        if kind == "agent":
            suite = "smoke" if asset.id == "eval-smoke" else "health"
            ds = asset.dataset
            choice.argv = [asset.id]
            if asset.id == "ui:lookup-page":
                choice.argv = ["ui", "run"]
                choice.notes.append("needs the one-time sign-in: rtpe-qa ui login --realm <realm> (a headed Edge; you sign in)")
            if asset.id == "sweep-smoke":
                choice.argv = ["sweep", "--smoke", "--service", ctx["service"]] + (
                    ["--operation", ctx["operation"]] if ctx.get("operation") else [])
            if asset.id == "sweep":
                choice.argv += ["--service", ctx["service"]] + (["--operation", ctx["operation"]] if ctx.get("operation") else [])
            if asset.id == "security-operations":
                choice.argv = ["security", "--operations", "--service", ctx["service"]] + (
                    ["--operation", ctx["operation"]] if ctx.get("operation") else [])
                choice.notes.append("no probe carries a valid token; every name, id and body string carries the run tag")
            choice.target = _resolve(ctx, env, suite=suite, dataset=dataset or ds)
            choice.dataset = dataset or ds
        elif kind == "recipe":
            data = load_recipe(name)
            options = recipe_datasets(data)
            if dataset and options and dataset not in options:
                raise GuardError(f"recipe {name} runs on {' or '.join(options)}, not {dataset}.")
            gap = data.get("account_gap") or {}
            if gap and not ctx.get("service_account"):
                use = _no_approval_needed(gap["use"], f"recipe {name} (account gap: {', '.join(gap['accounts'])} answer "
                                                      f"{gap['answer']})")
                ctx = {**ctx, "service_account": use}
                choice.notes.append(f"account gap: {', '.join(gap['accounts'])} answer {gap['answer']}; planned with "
                                    f"{use} (catalog/lifecycles.yaml)")
            unblocked = [e for e in data.get("unblocked_for") or [] if e.get("realm") == _canonical(ctx["realm"])]
            if data.get("blocked") and unblocked and not ctx.get("service_account"):
                use = _no_approval_needed([e["account"] for e in unblocked], f"recipe {name} (blocked elsewhere by a finding)")
                ctx = {**ctx, "service_account": use}
                choice.notes.append(f"blocked elsewhere by a finding; planned with {use}, where it was "
                                    "verified absent (unblocked_for)")
            ds = dataset if dataset in options else dataset_for(data, ctx.get("service_account"))
            choice.argv = ["recipe", "run", name] + (["--run-tag", ctx["run_tag"]] if ctx.get("run_tag") else [])
            if ec_account(ctx.get("service_account")):  # an explicit EC account resolves to its heavy target (as the CLI)
                choice.target = _suite_target(ctx, env, data["suite"], dataset=ds)
            else:
                choice.target = _resolve(ctx, env, suite=data["suite"], dataset=ds)
            reason = blocked_for(data, choice.target.service_account.name, choice.target.realm)
            if reason:
                raise GuardError(reason)
            problem = account_gap(data, choice.target.service_account)
            if problem:
                raise GuardError(problem)
            choice.dataset = ds
            others = _other_accounts(choice.target, data["suite"], options)
            if others and not ctx.get("service_account"):
                choice.notes.append(f"also valid with --service-account: {', '.join(others)}")
        elif kind == "load":
            profile = LOAD_PROFILE.get(test_type, "stepped")
            spec = load_workload_spec(name)
            ds = spec.get("dataset")
            if dataset and ds and dataset != ds:
                raise GuardError(f"workload {name} reads {ds}, not {dataset}.")
            if spec.get("generated") and readload.suite_of(ds) in ("customer_like", "heavy"):
                suite = readload.suite_of(ds)  # company-p serves companyp-default (user 2026-11-27); EC lists: the EC pool
            else:
                suite = {"soak": "soak", "spike": "spike"}.get(profile, "load")
            choice.target = _resolve(ctx, env, suite=suite, dataset=ds)
            ctx["target_realm"] = choice.target.realm
            ctx["tenant"] = choice.target.service_account.tenant_id  # the routing, so the budget, can differ per tenant
            ctx["environment"] = choice.target.service_account.environment_id
            gap = choice.target.service_account.denied_reason(spec["service"]) if spec.get("generated") else None
            if gap:
                raise GuardError(f"account gap: {choice.target.service_account.name} may not call {spec['service']} here ({gap})")
            choice.argv = ["load", "--profile", profile, "--workload", name] + _load_rates(ctx, asset, test_type, bool(spec.get("generated")))
            choice.dataset = ds
            choice.duration_s = _load_duration(choice.target, profile, name, choice.argv)
            choice.long = longrun.is_long(choice.duration_s, longrun.limit_for(choice.target.service_account.name))
            if spec.get("generated"):
                choice.notes.append("generated read workload: every eligible read endpoint of the service; rates from the budget "
                                    "(catalog/capacity.yaml); a verification pass sends each endpoint once before k6")
                if asset.writes:
                    choice.notes.append("its run-owned fixture is created before the load and deleted after it (never under load); "
                                        "then rtpe-qa leftovers --run-tag <tag> (read-only)")
            choice.notes.append("run --profile sanity first (1 rps, 30 s); compare with the Prometheus baseline afterwards (rtpe-qa compare)")
        elif kind == "k6":
            items = _k6_items(asset)
            steps, cleanups = executors.k6_sequence(items, run_tag=ctx.get("run_tag"))
            suite = next(s for s in ("heavy", "performance", "functional", "smoke", "health")
                         if s in {executors.k6_scenario_suite(x) for x in steps + cleanups})
            currency = _k6_currency_scenarios(steps)
            if currency and not ctx.get("service_account"):
                allowed = [e["account"] for s in currency for e in executors.k6_unblocked_for(s)
                           if e.get("realm") == _canonical(ctx["realm"])]
                if not allowed:
                    raise GuardError(executors.k6_restricted(currency[0], "the default account", _canonical(ctx["realm"])))
                account = _no_approval_needed(allowed, f"k6 {', '.join(currency)} (creates currencies)")
                ctx = {**ctx, "service_account": account}
                choice.notes.append(f"creates currencies (restricted, user decision 2026-11-27): planned with {account}, "
                                    "where it may run live (unblocked_for, catalog/executors.yaml)")
            choice.target = _suite_target(ctx, env, suite)
            for s in currency:
                reason = executors.k6_restricted(s, choice.target.service_account.name, choice.target.realm)
                if reason:
                    raise GuardError(reason)
            _tag, step_plans, cleanup_plans = executors.k6_plans(choice.target, steps, cleanups, live=False, run_tag=ctx.get("run_tag"))
            choice.underlying = "\n".join(f"[{s}] cd {p.cwd}; {' '.join(p.command)}  env: " + " ".join(f"{k}={v}" for k, v in p.env.items())
                                          for s, p in zip(steps + cleanups, step_plans + cleanup_plans))
            choice.argv = ["k6-suite", *items] + (["--run-tag", ctx["run_tag"]] if ctx.get("run_tag") else [])
            choice.long = any(p.long for p in step_plans + cleanup_plans)  # duration set by the script: unknown
            if cleanups:
                choice.notes.append(f"cleanup always runs at the end: {', '.join(cleanups)}")
            exception = _rule7_exception(asset)
            if exception:
                choice.notes.append(f"rule 7 exception ({exception['by']}, {exception['date']}): {exception['decision']}")
        elif kind == "legacy":
            items = _legacy_items(asset, ctx)
            names = legacy.resolve_names(items)
            ds = legacy.sequence_dataset(names)
            if dataset and ds and dataset != ds:
                raise GuardError(f"{name} reads {ds}, not {dataset}.")
            choice.target = _suite_target(ctx, env, legacy.sequence_suite(names), dataset=ds)
            plan = legacy.plan(choice.target, items, run_tag=ctx.get("run_tag"))
            choice.underlying = "\n".join(f"cd {p.cwd}; {' '.join(p.command)}  env: " + " ".join(f"{k}={v}" for k, v in p.env.items())
                                          + f"  secrets: {', '.join(p.secret_env)}" for p in plan.steps + plan.cleanups)
            choice.argv = ["k6-legacy", *items] + (["--run-tag", ctx["run_tag"]] if ctx.get("run_tag") else [])
            choice.dataset = ds
            choice.long = any(p.long for p in plan.steps + plan.cleanups)  # duration set by the script: unknown
            if plan.cleanups:
                choice.notes.append(f"cleanup always runs at the end: {', '.join(p.command[-1] for p in plan.cleanups)}")
        elif kind == "playwright":
            runner = catalog.load("executors")["playwright_runner"]
            canonical = _canonical(ctx["realm"])
            allowed = runner["accounts_by_realm"].get(canonical) or []
            if not allowed:
                raise GuardError(f"the Playwright suite allows no account in {canonical} (env.ts REALM_RULES).")
            account = ctx.get("service_account") or _no_approval_needed(allowed, f"the Playwright suite in {canonical} "
                                                                                  "(env.ts REALM_RULES)")
            creators = list((runner.get("cleanup") or {}))
            if name in (runner.get("cleanup") or {}).values():
                items = creators  # a delete group is planned with the group that creates the data
            elif name in (runner.get("reads_code") or []) and not ctx.get("run_tag"):
                items = creators + [name]
            else:
                items = [name]
            steps, cleanups, _notes = executors.playwright_sequence(items, code=ctx.get("run_tag"))
            writes = any(runner["writes"][g] for g in steps + cleanups)
            choice.target = _suite_target({**ctx, "service_account": account}, env, "e2e" if writes else "smoke")
            plans = [executors.playwright_plan(choice.target, g, code=ctx.get("run_tag") or "<run tag>") for g in steps + cleanups]
            choice.underlying = "\n".join(f"[{g}] cd {p.cwd}; {' '.join(p.command)}" for g, p in zip(steps + cleanups, plans))
            choice.argv = ["playwright", *items] + (["--code", ctx["run_tag"]] if ctx.get("run_tag") else [])
            if cleanups:
                choice.notes.append(f"cleanup always runs at the end: {', '.join(cleanups)} (same CODE)")
            ctx = {**ctx, "service_account": account}
        elif kind == "tool":
            choice.problem = (f"a tool runs inside a test session: `rtpe-qa session open --realm {ctx['realm']} [--live]`, "
                              f"`rtpe-qa plan-prerequisites {name} --session <tag>`, `rtpe-qa tool {name} --session <tag> ...`, "
                              "`rtpe-qa session close <tag>` (or the MCP tools of the same names)")
        else:
            raise GuardError(f"unknown executor kind {kind}")
    except NeedsChoice as exc:
        choice.account_choice = [a.name for a in exc.candidates]
        choice.problem = None
        recommended = choice.account_choice[0]
        choice.notes.append(f"choose the service account: {', '.join(choice.account_choice)} (recommended: {recommended}, "
                            "one EC account per concurrent run)" if asset.suite == "heavy" or "rtpe-ec" in recommended
                            else f"choose the service account: {', '.join(choice.account_choice)} (recommended: {recommended})")
        retry = build_choice(asset, {**ctx, "service_account": recommended}, test_type, keys, env)
        retry.account_choice, retry.notes = choice.account_choice, choice.notes + retry.notes
        return retry
    except (GuardError, KeyError) as exc:
        choice.problem = str(exc.args[0] if exc.args else exc)
    if choice.long and choice.problem is None:
        limit = longrun.limit_for(choice.target.service_account.name) if choice.target else longrun.LIMIT_S
        choice.notes.append(longrun.note(choice.duration_s, allow_long=False, limit_s=limit))
    choice.argv = choice.argv + _target_argv(ctx, command=choice.argv[0]) if choice.argv else []
    return choice


def _load_duration(target: Target, profile: str, workload: str, argv: list[str]) -> float:
    """Planned duration of the load command: the same plan `rtpe-qa load` builds (nothing is sent)."""
    from .auth import TokenProvider
    from .generic import GenericClient
    from .http import Http
    from .load import plan_load, total_seconds
    from .protected import DataGuard, new_run_tag

    def value(flag: str) -> str | None:
        return argv[argv.index(flag) + 1] if flag in argv else None

    http = Http(dry_run=True)
    client = GenericClient(target, http, TokenProvider(target, http, dry_run=True), guard=DataGuard(new_run_tag()))
    rate, base = value("--rate"), value("--base")
    plan = plan_load(client, profile, workload=workload, rate=float(rate) if rate else None, base=float(base) if base else None,
                     duration=value("--duration"), testid=client.guard.run_tag)
    return float(total_seconds(plan.stages))


def _canonical(realm: str) -> str:
    from .target import canonical_realm

    return canonical_realm(realm)[0]


def _resolve(ctx: dict, env: Mapping[str, str], *, suite: str, dataset: str | None) -> Target:
    return resolve_target(ctx["realm"], suite=suite, namespace=ctx["namespace"], service_account=ctx.get("service_account"),
                          dataset=dataset, cloud=ctx.get("cloud"), env=env)


def _suite_target(ctx: dict, env: Mapping[str, str], suite: str, dataset: str | None = None) -> Target:
    return executors.suite_target(suite, ctx["realm"], namespace=ctx["namespace"], service_account=ctx.get("service_account"),
                                  cloud=ctx.get("cloud"), dataset=dataset, env=env)


def _other_accounts(target: Target, suite: str, datasets: list[str]) -> list[str]:
    """The other cataloged accounts valid for the recipe on this realm (with their tenant), for --service-account; the
    ones that need the user's approval before every use say so."""
    from .target import candidates, needs_approval

    if suite == "heavy" or target.tier != "safe":
        return []
    accounts = catalog.load("service-accounts")["service_accounts"]
    names = {a.name for ds in (datasets or [None]) for a in candidates(target.realm, target.tier, suite, ds)}
    names = {n for n in names if n in accounts and n != target.service_account.name}
    return [f"{n} ({accounts[n].get('tenant') or accounts[n].get('tenant_id')})"
            + (" [the user's approval first: --approval <id>]" if needs_approval(n) else "") for n in sorted(names)]


# ----------------------------------------------------------------------------- planning


def plan_test(*, service: str, test_type: str, realm: str, operation_id: str | None = None, path: str | None = None,
              namespace: str = "PODPPS", service_account: str | None = None, cloud: str | None = None,
              dataset: str | None = None, run_tag: str | None = None, executor: str | None = None,
              env: Mapping[str, str] | None = None, approval: str | None = None) -> TestPlan:
    """approval: the approval id the user gave for an account that asks before every use; the planned commands carry
    it (--approval), and nothing picks such an account unless --service-account names it."""
    env = {} if env is None else env
    column = coverage.column_of(test_type)
    ops = resolve_operations(service, operation_id, path)
    service_wide = not (operation_id or path)
    excluded = [o for o in ops if policy.exclusion(o)]
    if service_wide:  # excluded by rule: never planned, reported apart
        ops = [o for o in ops if not policy.exclusion(o)]
    keys = {o.key for o in ops if not policy.exclusion(o)}
    ctx = {"realm": realm, "namespace": namespace, "service_account": service_account, "cloud": cloud, "dataset": dataset,
           "run_tag": run_tag, "service": service, "approval": approval,
           "operation": ops[0].operation_id if not service_wide else None}
    found = candidates(keys, test_type)
    if executor:
        found = [a for a in found if a.id == executor]
        if not found:
            raise GuardError(f"{executor} does not cover this request for type {test_type} (see `rtpe-qa matrix --executors`).")
    blocked = [a for a in found if a.blocked]
    choices = [build_choice(a, dict(ctx), test_type, keys, env) for a in found if not a.blocked]
    usable = [c for c in choices if c.problem is None]
    unusable = [c for c in choices if c.problem is not None]
    if service_wide:
        usable.sort(key=lambda c: (-c.covers, _switches_account(c.asset, service_account), RANK[c.asset.kind], c.asset.writes,
                                   _other_dataset(c.asset), _ec_mismatch(c.asset, test_type), c.asset.id))
    else:
        usable.sort(key=lambda c: (_switches_account(c.asset, service_account), RANK[c.asset.kind], c.asset.writes,
                                   _other_dataset(c.asset), _ec_mismatch(c.asset, test_type), len(c.asset.ops), c.asset.id))
    by_op = manifests.components_by_operation()
    components = sorted({name for k in keys for name in by_op.get(k, [])}) if not service_wide else []
    cover = _cover(usable, keys) if service_wide else usable[:1]
    covered = set().union(*(c.asset.ops for c in cover)) if cover else set()
    uncovered = [o for o in ops if o.key not in covered]
    plan = TestPlan(service, test_type, column, ops, service_wide, usable[0] if usable else None, usable[1:], unusable,
                    blocked, components, [], uncovered, cover, excluded)
    plan.suggestions = _suggestions(plan, ctx)
    return plan


def _cover(usable: list[Choice], keys: set[str]) -> list[Choice]:
    """Greedy set cover: the executors (in ranking order on ties) that together send every coverable operation."""
    remaining, out = set(keys), []
    while remaining:
        best = max(usable, key=lambda c: len(c.asset.ops & remaining), default=None)
        if best is None or not best.asset.ops & remaining:
            break
        out.append(best)
        remaining -= best.asset.ops
    return out


def _other_dataset(asset: Asset) -> bool:
    """True when the executor reads a dataset the default account does not hold (companyp-default, or the EC tenant's
    lists, which name their accounts): it is offered after the default account's executors; choosing --dataset or
    --service-account selects it."""
    from .target import load_service_accounts

    default = (catalog.load("service-accounts").get("selection") or {}).get("default_in_safe_realms")
    named = ((readload.model()["datasets"].get(asset.dataset) or {}).get("accounts") or []) if asset.dataset else []
    if named:
        return default not in named
    cataloged = catalog.load("datasets").get("datasets") or {}
    if not asset.dataset or asset.dataset not in cataloged:
        return False
    account = load_service_accounts().get(default)
    return account is not None and asset.dataset not in account.datasets


def _ec_mismatch(asset: Asset, test_type: str) -> bool:
    """CLAUDE.md rule 7: mass writes under load belong to an EC account (heavy suite); everything else should not
    need one. True when the executor is on the wrong side of that rule (ranked later), unless the user recorded an
    exception for it (catalog/executors.yaml `rule7_exception`)."""
    if _rule7_exception(asset):
        return False
    if asset.role == "read-load":  # reads only under load; its small fixture is created before the load and deleted after
        return False
    mass_writes = asset.writes and test_type in ("load", "soak", "spike", "stress", "performance")
    return mass_writes != (asset.suite == "heavy")


def _rule7_exception(asset: Asset) -> dict | None:
    if asset.kind != "k6":
        return None
    scenario = catalog.load("executors")["k6_modern_runner"]["scenarios"].get(asset.id.removeprefix("k6:")) or {}
    return scenario.get("rule7_exception")


def _suggestions(plan: TestPlan, ctx: dict) -> list[str]:
    out = []
    if plan.test_type == "ui":
        out.append("ui: the browser suite covers the Lookup page and the BFF reads it makes (rtpe-qa ui run); it needs one "
                   "interactive sign-in first (rtpe-qa ui login). Other pages have no browser test yet.")
    if plan.chosen is not None:
        return out
    if not plan.service_wide:
        op = plan.operations[0]
        why = policy.exclusion(op)
        if why:
            out.append(f"{op.key} is excluded by rule ({why[0]}): {why[1]}. The agent never sends it, not even as a security probe.")
            sent_by = sorted(a.id for a in coverage.assets() if op.key in a.ops)
            if sent_by:
                out.append(f"external suites send it on their own data (not planned for it): {', '.join(sent_by)}")
            return out
        other = {}
        for a in coverage.assets():
            if op.key in a.ops and not a.blocked:
                for t in a.types:
                    if t != plan.test_type:
                        other.setdefault(t, []).append(a.id)
        if other:
            out.append("other test types that cover it: " + "; ".join(f"{t}: {', '.join(ids)}" for t, ids in sorted(other.items())))
        path_args = " ".join(f"--path {p}=<{p}>" for p in op.path_params)
        kind = openapi.classify(op)
        realm = ctx["realm"]
        if kind == "read":
            out.append(f"closest option, one guarded request: rtpe-qa call --realm {realm} {op.service} {op.operation_id} {path_args}".rstrip())
        else:
            out.append("closest option, a write: add a recipe step (it creates its own objects and deletes them in the same "
                       "run); `rtpe-qa call` only reads (user decision 2026-11-27)")
        out.append(f"to add a test: rtpe-qa example {op.service} {op.operation_id} (body skeleton from the spec), then a step in "
                   "recipes/*.yaml (cleanups always run)")
        if plan.test_type == "contract" and op.method != "GET":
            out.append("contract checks (rtpe-qa sweep) only cover GET operations.")
    else:
        if plan.test_type != "ui":
            out.append(f"no executor covers any {plan.service} operation for {plan.test_type}; see docs/test-matrix.md for the "
                       "types that do, or add a recipe (rtpe-qa example <service> <operationId>).")
    if plan.blocked:
        out.append("existing but blocked: " + "; ".join(f"{a.id} ({a.blocked})" for a in plan.blocked))
    if plan.unusable:
        out.append("covered, but not runnable on this target: " + "; ".join(f"{c.asset.id} ({c.problem})" for c in plan.unusable))
    return out


def _line(label: str, value: str) -> str:
    return f"{label:<17}: {value}"


def use_of(argv: list[str]) -> str | None:
    """What a planned command runs, as approvals name it (rtpe_qa.cli.command_use)."""
    from . import cli

    if not argv:
        return None
    try:
        return cli.command_use(cli.build_parser().parse_args(argv))
    except SystemExit:  # not a command line of this CLI (never planned)
        return argv[0]


INDENT = " " * 19


def format_plan(plan: TestPlan) -> str:
    what = (f"all {len(plan.operations)} eligible operations of {plan.service}" if plan.service_wide
            else f"{plan.operations[0].key} ({plan.operations[0].method} {plan.operations[0].path})")
    lines = [f"Plan: {plan.test_type} test of {what}  [matrix column: {plan.column}]"]
    if plan.components:
        comps = manifests.load_all()
        lines.append(_line("business action", "; ".join(
            f"{n} (requires: {', '.join(comps[n].requires) or '-'}; cleanup: {comps[n].cleanup or '-'})" for n in plan.components)))
    c = plan.chosen
    if c is None:
        lines.append(f"\nNo existing executor covers {what} for {plan.test_type}.")
        lines += [f"  - {s}" for s in plan.suggestions]
        return "\n".join(lines)
    a = c.asset
    status = "writes only run-tagged data of this run" if a.writes else "read-only"
    if a.role == "probe":
        status = "probes without a valid token; every name carries the run tag"
    if a.role == "read-load":
        status = "read-only under load" + ("; a small run-owned fixture is created before the load and deleted after it" if a.writes else "")
    lines.append(_line("executor", f"{a.id} ({coverage.KIND_LABELS[a.kind]}; types {', '.join(a.types)}; {status})"))
    lines.append(_line("covers", f"{c.covers} of {len(plan.operations)} requested operation(s); source {a.source}"))
    if c.target is not None:
        lines.append(c.target.describe(use=use_of(c.argv)))
    lines.append(_line("dataset", (c.dataset or "-") + (" (read-only, catalog/datasets.yaml)" if c.dataset else "")))
    if c.duration_s is not None or c.long:
        limit = longrun.limit_for(c.target.service_account.name) if c.target else longrun.LIMIT_S
        lines.append(_line("duration", longrun.human(c.duration_s) + (
            "" if not c.long else f" (long: > {limit // 60} min, live only with {longrun.FLAG})" if c.duration_s is not None
            else f": counted as long, live only with {longrun.FLAG}")))
    lines.append(_line("command", "rtpe-qa " + " ".join(c.argv)))
    lines.append(INDENT + "(dry run: nothing is sent; `rtpe-qa test ... --live` runs this command with --live)")
    if c.underlying:
        lines.append(_line("underlying", c.underlying.replace("\n", "\n" + INDENT)))
    for note in c.notes:
        lines.append(_line("note", note))
    if plan.service_wide and plan.uncovered:
        shown = ", ".join(o.operation_id for o in plan.uncovered[:12])
        more = f" (+{len(plan.uncovered) - 12} more)" if len(plan.uncovered) > 12 else ""
        lines.append(_line("not covered", f"{len(plan.uncovered)} of {len(plan.operations)} operations for {plan.test_type}: {shown}{more}"))
    if plan.service_wide and plan.excluded:
        lines.append(_line("excluded by rule", f"{len(plan.excluded)} operations never sent (docs/test-matrix.md, Excluded by rule): "
                                                + ", ".join(o.operation_id for o in plan.excluded[:8])
                                                + (f" (+{len(plan.excluded) - 8} more)" if len(plan.excluded) > 8 else "")))
    if plan.service_wide and len(plan.cover) > 1:
        reach = len(plan.operations) - len(plan.uncovered)
        lines.append(_line("whole service", f"{len(plan.cover)} executors cover the {reach} coverable operations "
                                            "(run in this order; with --live all of them run):"))
        for i, step in enumerate(plan.cover, 1):
            long = f", long: live only with {longrun.FLAG}" if step.long else ""
            lines.append(f"  {i}) rtpe-qa {' '.join(step.argv)}   [{step.asset.id}, {step.covers} operations{long}]")
    if plan.alternatives:
        lines.append(_line("alternatives", ""))
        for alt in plan.alternatives[:6]:
            lines.append(f"  - {alt.asset.id} (covers {alt.covers}): rtpe-qa {' '.join(alt.argv)}")
    if plan.unusable:
        lines.append(_line("not usable here", ""))
        for bad in plan.unusable[:6]:
            lines.append(f"  - {bad.asset.id}: {bad.problem}")
    if plan.blocked:
        lines.append(_line("blocked scripts", "; ".join(b.id for b in plan.blocked[:6])))
    lines += [f"  - {s}" for s in plan.suggestions]
    return "\n".join(lines)
