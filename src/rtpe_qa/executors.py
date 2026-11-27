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


def k6_suite_plan(target: Target, scenario: str, *, live: bool, extra: Mapping[str, str] | None = None) -> ExecPlan:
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
    path = ex["k6_modern"]["path"]
    return ExecPlan("k6", path, ["k6", "run", sc["file"]], env, {"PRIVATE_KEY_PATH": "from your environment"}, bool(sc.get("writes")))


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
