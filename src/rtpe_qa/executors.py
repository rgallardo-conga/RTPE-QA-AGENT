"""Runs the existing suites (rule 6: prefer an existing executor) with the agent's guards in front:
- k6 RTPEPerformanceTestSuite scenarios (health, smoke, high/heavy create-evaluate-delete);
- Playwright RTPE-API-Test-Suite (verify, gateway, load, delete groups).

The agent resolves realm, cloud, tenant and service account, refuses what the catalogs forbid, and passes
credentials only through the child process environment (PRIVATE_KEY_PATH for k6, PRIVATE_KEY content for
Playwright), never on the command line. Both suites keep their own guards as a second line of defense.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from . import catalog
from .protected import new_run_tag
from .target import GuardError, Target


@dataclass
class ExecPlan:
    tool: str
    cwd: str
    command: list[str]
    env: dict[str, str]          # non-secret variables (shown in the plan)
    secret_env: dict[str, str]   # names -> source description (values never shown)
    writes: bool

    def describe(self) -> str:
        shown = " ".join(f"{k}={v}" for k, v in self.env.items())
        secrets = ", ".join(f"{k} ({v})" for k, v in self.secret_env.items())
        return f"cwd     : {self.cwd}\ncommand : {' '.join(self.command)}\nenv     : {shown}\nsecrets : {secrets or '-'}\nwrites  : {self.writes}"


def _extra_env(pairs: Mapping[str, str], forbidden: list[str]) -> dict[str, str]:
    bad = [k for k in pairs if k.upper() in {f.upper() for f in forbidden}]
    if bad:
        raise GuardError(f"These variables are set by the agent or are not allowed: {', '.join(bad)}.")
    return dict(pairs)


def k6_scenario_suite(scenario: str) -> str:
    """Suite used to resolve the account of a k6 RTPEPerformanceTestSuite scenario (heavy = EC account)."""
    sc = catalog.load("executors")["k6_modern_runner"]["scenarios"].get(scenario) or {}
    return sc.get("suite") or ("smoke" if scenario.startswith("smoke") else "health" if not sc.get("writes") else "functional")


def suite_target(suite: str, realm: str, *, namespace: str = "PODPPS", service_account: str | None = None,
                 cloud: str | None = None, dataset: str | None = None, env: Mapping[str, str] | None = None) -> Target:
    """Target for an external suite. An explicitly chosen EC account means the heavy suite (qa2 only); another
    explicitly chosen account is accepted through the first suite its purpose allows."""
    from .target import NeedsChoice, resolve_target

    accounts = catalog.load("service-accounts")
    pool = accounts["ec_pool"]["members"]
    if service_account and any(service_account in (n, accounts["service_accounts"][n]["id"]) for n in pool):
        suite = "heavy"
    tried = [suite] + ([s for s in ("customer_like", "e2e", "functional", "smoke") if s != suite]
                       if service_account and suite != "heavy" else [])
    last: Exception | None = None
    for candidate in tried:
        try:
            return resolve_target(realm, suite=candidate, namespace=namespace, service_account=service_account,
                                  cloud=cloud, dataset=dataset, env=env)
        except NeedsChoice:
            raise
        except GuardError as exc:
            last = exc
    raise last or GuardError("No valid target.")


def k6_sequence(scenarios: list[str], *, run_tag: str | None) -> tuple[list[str], list[str]]:
    """(steps, cleanups) for k6 suite scenarios: own-data creators get their cleanup scenario appended (always run,
    reverse order); a cleanup scenario listed explicitly runs in the cleanup phase and needs the run tag of the data."""
    known = catalog.load("executors")["k6_modern_runner"]["scenarios"]
    steps: list[str] = []
    cleanups: list[str] = []
    for name in scenarios:
        sc = known.get(name)
        if sc is None:
            raise GuardError(f"Unknown k6 scenario {name!r}. Known: {', '.join(known)}.")
        if sc.get("role") == "cleanup":
            if run_tag is None and not steps:
                raise GuardError(f"k6 {name} deletes the data of one run: pass --run-tag of the run that created it.")
            if name not in cleanups:
                cleanups.append(name)
            continue
        steps.append(name)
        cleanup = sc.get("cleanup")
        if cleanup and cleanup != "self" and cleanup not in cleanups:
            cleanups.append(cleanup)
    return steps, list(reversed(cleanups))


def k6_plans(target: Target, steps: list[str], cleanups: list[str], *, live: bool, extra: Mapping[str, str] | None = None,
             run_tag: str | None = None) -> tuple[str | None, list[ExecPlan], list[ExecPlan]]:
    """Plans for a k6 sequence. One RESOURCE_PREFIX (run tag) for the data the sequence creates; a read scenario
    alone keeps the suite's default prefix unless --run-tag names the run whose data it must read."""
    known = catalog.load("executors")["k6_modern_runner"]["scenarios"]
    creates = any(known[s].get("own_data") for s in steps)
    tag = run_tag or (new_run_tag() if creates or cleanups else None)
    plans = [k6_suite_plan(target, s, live=live, extra=extra, run_tag=tag if (creates or run_tag or known[s].get("own_data")) else None)
             for s in steps]
    return tag, plans, [k6_suite_plan(target, s, live=live, extra=extra, run_tag=tag) for s in cleanups]


def k6_suite_plan(target: Target, scenario: str, *, live: bool, extra: Mapping[str, str] | None = None,
                  run_tag: str | None = None) -> ExecPlan:
    ex = catalog.load("executors")
    runner = ex["k6_modern_runner"]
    sc = runner["scenarios"].get(scenario)
    if sc is None:
        raise GuardError(f"Unknown k6 scenario {scenario!r}. Known: {', '.join(runner['scenarios'])}.")
    if sc.get("writes") and target.tier != "safe":
        raise GuardError(f"k6 {scenario} writes data: only in safe realms.")
    if sc.get("suite") == "heavy" and target.suite != "heavy":
        raise GuardError(f"k6 {scenario} is heavy: it needs an EC account (qa2), i.e. --service-account rtpe-ec|rtpe-ec2|rtpe-ec3.")
    sa = target.service_account
    env = {
        "CLOUD": runner["cloud_value"][target.cloud],
        "REALM": runner["region_value"].get(target.realm, target.realm),
        "NAMESPACE": target.namespace,
        "DRY_RUN": "false" if live else "true",
    }
    if target.tier == "safe":
        env["SERVICE_ACCOUNT_ID"] = sa.id
        if sa.tenant_id:
            env["TENANT_ID"] = sa.tenant_id
        if sa.environment_id:
            env["TENANT_ENVIRONMENT_ID"] = sa.environment_id
    if target.tier == "preview":
        env["ALLOW_PREVIEW"] = "true"
    if target.tier == "prod":
        env["ALLOW_PROD"] = "true"
    env.update(sc.get("env") or {})
    env.update(_extra_env(extra or {}, runner["forbidden_env"]))
    if sc.get("own_data"):
        # objects of the run are named <run tag>_DIM_1, <run tag>_PM_1, ... (CLAUDE.md rule 4)
        env["RESOURCE_PREFIX"] = run_tag or new_run_tag()
    elif run_tag:
        env["RESOURCE_PREFIX"] = run_tag  # read the data that run created
    path = ex["k6_modern"]["path"]
    return ExecPlan("k6", path, ["k6", "run", sc["file"]], env, {"PRIVATE_KEY_PATH": "from your environment"}, bool(sc.get("writes")))


def playwright_sequence(groups: list[str], *, code: str | None) -> tuple[list[str], list[str], list[str]]:
    """(steps, cleanups, notes) for Playwright groups: `load` gets `delete` appended (always run, same CODE);
    `delete` alone needs the CODE of the run whose data it removes."""
    runner = catalog.load("executors")["playwright_runner"]
    cleanup_of = runner.get("cleanup") or {}
    steps: list[str] = []
    cleanups: list[str] = []
    notes: list[str] = []
    for group in groups:
        if group not in runner["groups"]:
            raise GuardError(f"Unknown Playwright group {group!r}. Known: {', '.join(runner['groups'])}.")
        creators = [s for s in steps if s in cleanup_of]
        if group in cleanup_of.values():
            if code is None and not creators:
                raise GuardError(f"Playwright {group} deletes the data of one run: pass --code of the run that created it.")
            if group not in cleanups:
                cleanups.append(group)
            continue
        if group in (runner.get("reads_code") or []) and code is None and not creators:
            notes.append(f"{group} reads data named with CODE: without load before it (or --code of an earlier run) it finds nothing")
        steps.append(group)
        if cleanup_of.get(group) and cleanup_of[group] not in cleanups:
            cleanups.append(cleanup_of[group])
    return steps, cleanups, notes


def playwright_plan(target: Target, group: str, *, code: str, extra: Mapping[str, str] | None = None) -> ExecPlan:
    ex = catalog.load("executors")
    runner = ex["playwright_runner"]
    if group not in runner["groups"]:
        raise GuardError(f"Unknown Playwright group {group!r}. Known: {', '.join(runner['groups'])}.")
    allowed = runner["accounts_by_realm"].get(target.realm)
    if not allowed:
        raise GuardError(f"The Playwright suite allows no account for realm {target.realm} (env.ts REALM_RULES).")
    if target.service_account.name not in allowed:
        raise GuardError(
            f"The Playwright suite only accepts {', '.join(allowed)} in {target.realm} (env.ts REALM_RULES); "
            f"pass --service-account {allowed[0]}."
        )
    writes = bool(runner["writes"][group])
    if writes and target.tier != "safe":
        raise GuardError(f"Playwright {group} writes data: only in safe realms.")
    env = {"CLOUD": target.cloud, "REALM": target.realm, "SA_ID": target.service_account.id,
           "NAMESPACE": target.namespace, "CODE": code, "CI": "true"}
    env.update(_extra_env(extra or {}, runner["forbidden_env"]))
    path = ex["playwright_api"]["path"]
    return ExecPlan("playwright", path, ["npx", "playwright", "test", runner["groups"][group]], env,
                    {"PRIVATE_KEY": "PEM content read from PRIVATE_KEY_PATH"}, writes)


def run(plan: ExecPlan, env: Mapping[str, str]) -> int:
    exe = plan.command[0]
    if shutil.which(exe) is None:
        raise GuardError(f"{exe} is not installed or not on PATH.")
    if not Path(plan.cwd).exists():
        raise GuardError(f"Suite folder not found: {plan.cwd}")
    child = dict(os.environ)
    child.update(plan.env)
    key_path = env.get("PRIVATE_KEY_PATH")
    if not key_path:
        raise GuardError("PRIVATE_KEY_PATH is not set.")
    if plan.tool == "k6":
        child["PRIVATE_KEY_PATH"] = key_path
    else:
        child["PRIVATE_KEY"] = Path(key_path).read_text(encoding="utf-8")
    shell = os.name == "nt" and exe == "npx"  # npx is a .cmd on Windows
    return subprocess.run(plan.command, cwd=plan.cwd, env=child, shell=shell).returncode
