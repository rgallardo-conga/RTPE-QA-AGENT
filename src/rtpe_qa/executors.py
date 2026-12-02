"""Runs the existing suites (rule 6: prefer an existing executor) with the agent's guards in front:
- k6 RTPEPerformanceTestSuite scenarios (health, smoke, high/heavy create-evaluate-delete);
- Playwright RTPE-API-Test-Suite (verify, gateway, load, delete groups).

The agent resolves realm, cloud, tenant and service account, refuses what the catalogs forbid, and passes
credentials only through the child process environment (PRIVATE_KEY_PATH for k6, PRIVATE_KEY content for
Playwright), never on the command line. Both suites keep their own guards as a second line of defense.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from . import catalog, longrun, pause
from .protected import RUN_TAG_RE, new_run_tag
from .target import GuardError, Target


@dataclass
class ExecPlan:
    tool: str
    cwd: str
    command: list[str]
    env: dict[str, str]          # non-secret variables (shown in the plan)
    secret_env: dict[str, str]   # names -> source description (values never shown)
    writes: bool
    out_dir: str = ""            # every file the child writes goes here: runs/<id>/outputs, inside the agent's folder
    long: bool = False           # a load-type scenario or script: its duration is set by the script (unknown), so long
    label: str = ""              # scenario or script name, for messages
    realm: str = ""              # canonical realm of the target (rtpe_qa.pause)
    smoke: bool = False          # a smoke scenario (or its cleanup): writes allowed where only smoke tests write
    points: str = ""             # live smoke k6 runs: k6's JSON output (per-request points) for the run report
    account: str = ""            # service account the suite signs in as (the approval gate, rtpe_qa.auth.authorize)

    def describe(self) -> str:
        shown = " ".join(f"{k}={v}" for k, v in self.env.items())
        secrets = ", ".join(f"{k} ({v})" for k, v in self.secret_env.items())
        return (f"cwd     : {self.cwd}\ncommand : {' '.join(self.command)}\nenv     : {shown}\nsecrets : {secrets or '-'}\n"
                f"writes  : {self.writes}\noutputs : {self.out_dir}")


def output_dir(run_id: str) -> Path:
    """Where an external suite writes (reports, summaries, temp files). User decision 2026-11-27: the agent writes only
    inside its own folder, never in the suites' folders: k6 runs from here with absolute script paths, Playwright gets
    --output here and a console reporter, and TEMP/TMP/TMPDIR point here."""
    from .report import runs_dir

    return runs_dir() / run_id / "outputs"


def _output_env(out: Path) -> dict[str, str]:
    tmp = str(out / "tmp")
    return {"TEMP": tmp, "TMP": tmp, "TMPDIR": tmp}


def _extra_env(pairs: Mapping[str, str], forbidden: list[str], pattern: str | None = None) -> dict[str, str]:
    """--env pairs for an external suite: variables set by the agent, and (pattern) variables that name objects, are
    refused, so a run can never point the suite at objects it did not create."""
    bad = [k for k in pairs if k.upper() in {f.upper() for f in forbidden} or (pattern and re.search(pattern, k))]
    if bad:
        raise GuardError(f"These variables are set by the agent or name objects, so they are not allowed: {', '.join(bad)}.")
    return dict(pairs)


def _check_reused(tag: str | None, what: str) -> None:
    if tag is not None and not RUN_TAG_RE.fullmatch(tag):
        raise GuardError(f"Invalid {what} {tag!r}: expected a run tag QA<yyyymmddHHMM><4 chars>.")


REUSE_RULE = ("objects of earlier runs are existing data: they are read, never written or deleted; a delete runs only in "
              "the invocation that created the data (user decision 2026-11-27)")


def k6_scenario_suite(scenario: str) -> str:
    """Suite used to resolve the account of a k6 RTPEPerformanceTestSuite scenario (heavy = EC account)."""
    sc = catalog.load("executors")["k6_modern_runner"]["scenarios"].get(scenario) or {}
    return sc.get("suite") or ("smoke" if scenario.startswith("smoke") else "health" if not sc.get("writes") else "functional")


def k6_unblocked_for(scenario: str) -> list[dict[str, str]]:
    """[{account, realm}] where a restricted scenario (creates_currencies) may run live."""
    sc = catalog.load("executors")["k6_modern_runner"]["scenarios"].get(scenario) or {}
    return list(sc.get("unblocked_for") or []) if sc.get("creates_currencies") else []


def k6_restricted(scenario: str, account: str, realm: str) -> str | None:
    """Why a live run of this scenario is refused for the account and realm, or None. A scenario that creates currencies
    runs live only where `unblocked_for` lifts the restriction (user decision 2026-11-27, finding
    conversion-delete-currency-500: a failed currency DELETE leaves the currency in place)."""
    sc = catalog.load("executors")["k6_modern_runner"]["scenarios"].get(scenario) or {}
    if not sc.get("creates_currencies"):
        return None
    allowed = sc.get("unblocked_for") or []
    if any(e.get("account") == account and e.get("realm") == realm for e in allowed):
        return None
    where = ", ".join(f"{e['account']} ({e['realm']})" for e in allowed) or "no account"
    return (f"k6 {scenario} creates currencies, which is restricted (user decision 2026-11-27, finding "
            f"conversion-delete-currency-500): live only with {where}; {account} in {realm} is not one of them.")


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
    reverse order). A cleanup scenario runs only as the cleanup of its create in this same invocation. run_tag (an
    earlier run's RESOURCE_PREFIX) is only for scenarios that read."""
    _check_reused(run_tag, "--run-tag")
    known = catalog.load("executors")["k6_modern_runner"]["scenarios"]
    steps: list[str] = []
    cleanups: list[str] = []
    explicit: list[str] = []
    for name in scenarios:
        sc = known.get(name)
        if sc is None:
            raise GuardError(f"Unknown k6 scenario {name!r}. Known: {', '.join(known)}.")
        if sc.get("blocked"):
            raise GuardError(f"k6 {name} is blocked: {sc['blocked']} (catalog/executors.yaml).")
        if run_tag is not None and sc.get("writes"):
            raise GuardError(f"k6 {name} writes or deletes data, so it never takes --run-tag: {REUSE_RULE}.")
        if sc.get("role") == "cleanup":
            explicit.append(name)
            continue
        steps.append(name)
        cleanup = sc.get("cleanup")
        if cleanup and cleanup != "self" and cleanup not in cleanups:
            cleanups.append(cleanup)
    for name in explicit:
        if name not in cleanups:
            creators = [s for s, c in known.items() if c.get("cleanup") == name]
            raise GuardError(f"k6 {name} deletes data: it runs only as the cleanup of {', '.join(creators) or 'its create'} in "
                             f"the same invocation; {REUSE_RULE}.")
    return steps, list(reversed(cleanups))


def k6_plans(target: Target, steps: list[str], cleanups: list[str], *, live: bool, extra: Mapping[str, str] | None = None,
             run_tag: str | None = None) -> tuple[str | None, list[ExecPlan], list[ExecPlan]]:
    """Plans for a k6 sequence. One RESOURCE_PREFIX (run tag) for the data the sequence creates; a read scenario
    alone keeps the suite's default prefix unless --run-tag names the run whose data it must read."""
    known = catalog.load("executors")["k6_modern_runner"]["scenarios"]
    creates = any(known[s].get("own_data") for s in steps)
    tag = run_tag or (new_run_tag() if creates or cleanups else None)
    out_id = tag or new_run_tag()  # one outputs folder per invocation
    plans = [k6_suite_plan(target, s, live=live, extra=extra, run_tag=tag if (creates or run_tag or known[s].get("own_data")) else None,
                           out_id=out_id) for s in steps]
    return tag, plans, [k6_suite_plan(target, s, live=live, extra=extra, run_tag=tag, out_id=out_id) for s in cleanups]


def k6_suite_plan(target: Target, scenario: str, *, live: bool, extra: Mapping[str, str] | None = None,
                  run_tag: str | None = None, out_id: str | None = None) -> ExecPlan:
    ex = catalog.load("executors")
    runner = ex["k6_modern_runner"]
    sc = runner["scenarios"].get(scenario)
    if sc is None:
        raise GuardError(f"Unknown k6 scenario {scenario!r}. Known: {', '.join(runner['scenarios'])}.")
    if sc.get("writes") and target.tier != "safe":
        raise GuardError(f"k6 {scenario} writes data: only in safe realms.")
    if sc.get("suite") == "heavy" and target.suite != "heavy":
        raise GuardError(f"k6 {scenario} is heavy: it needs an EC account (qa2), i.e. --service-account rtpe-ec|rtpe-ec2|rtpe-ec3.")
    restricted = k6_restricted(scenario, target.service_account.name, target.realm) if live else None
    if restricted:
        raise GuardError(restricted)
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
    env.update(_extra_env(extra or {}, runner["forbidden_env"], runner.get("forbidden_env_pattern")))
    if sc.get("own_data"):
        # objects of the run are named <run tag>_DIM_1, <run tag>_PM_1, ... (CLAUDE.md rule 4)
        env["RESOURCE_PREFIX"] = run_tag or new_run_tag()
    elif run_tag:
        env["RESOURCE_PREFIX"] = run_tag  # read the data that run created
    out = output_dir(out_id or run_tag or new_run_tag())
    env.update(_output_env(out))
    path = ex["k6_modern"]["path"]
    creator = next((c for c in runner["scenarios"].values() if c.get("cleanup") == scenario), None)  # a cleanup scenario
    smoke = "smoke" in (sc.get("types") or ()) or bool(creator and "smoke" in (creator.get("types") or ()))
    smoke = smoke and not longrun.is_load_type(sc.get("types") or ())
    command = ["k6", "run"]
    points = ""
    if live and smoke:  # one short iteration: k6's per-request points give the run report its per-operation verdicts
        points = str(out / f"k6-{scenario}.json")
        command += ["--summary-export", str(out / f"summary-{scenario}.json"), "--out", f"json={points}"]
    return ExecPlan("k6", str(out), command + [str(Path(path) / sc["file"])], env,
                    {"PRIVATE_KEY_PATH": "from your environment"}, bool(sc.get("writes")), str(out),
                    long=longrun.is_load_type(sc.get("types") or ()), label=f"k6 scenario {scenario}", realm=target.realm,
                    smoke=smoke, points=points, account=sa.name)


def playwright_sequence(groups: list[str], *, code: str | None) -> tuple[list[str], list[str], list[str]]:
    """(steps, cleanups, notes) for Playwright groups: `load` gets `delete` appended (always run, same new CODE).
    `delete` runs only after `load` in this same invocation; code (an earlier run's CODE) is only for groups that read."""
    _check_reused(code, "--code")
    runner = catalog.load("executors")["playwright_runner"]
    cleanup_of = runner.get("cleanup") or {}
    steps: list[str] = []
    cleanups: list[str] = []
    explicit: list[str] = []
    notes: list[str] = []
    for group in groups:
        if group not in runner["groups"]:
            raise GuardError(f"Unknown Playwright group {group!r}. Known: {', '.join(runner['groups'])}.")
        if code is not None and runner["writes"][group]:
            raise GuardError(f"Playwright {group} writes or deletes data, so it never takes --code: {REUSE_RULE}.")
        if group in cleanup_of.values():
            explicit.append(group)
            continue
        creators = [s for s in steps if s in cleanup_of]
        if group in (runner.get("reads_code") or []) and code is None and not creators:
            notes.append(f"{group} reads data named with CODE: without load before it (or --code of an earlier run) it finds nothing")
        steps.append(group)
        if cleanup_of.get(group) and cleanup_of[group] not in cleanups:
            cleanups.append(cleanup_of[group])
    for group in explicit:
        if group not in cleanups:
            creators = [g for g, c in cleanup_of.items() if c == group]
            raise GuardError(f"Playwright {group} deletes data: it runs only after {', '.join(creators)} in the same invocation "
                             f"(same new CODE); {REUSE_RULE}.")
    return steps, cleanups, notes


def playwright_excluded() -> dict[str, str]:
    """Spec files never run by the agent (catalog/executors.yaml playwright_runner.excluded_specs): they change tenant-wide
    configuration or objects with fixed names that may exist before the run."""
    return dict(catalog.load("executors")["playwright_runner"].get("excluded_specs") or {})


def playwright_files(group: str) -> list[str]:
    """The spec files a group runs: the group's pattern over the inventoried specs, minus the excluded ones."""
    from . import inventory

    runner = catalog.load("executors")["playwright_runner"]
    if group not in runner["groups"]:
        raise GuardError(f"Unknown Playwright group {group!r}. Known: {', '.join(runner['groups'])}.")
    excluded = playwright_excluded()
    return sorted(f for f in inventory.entries("playwright")
                  if fnmatch.fnmatch(f, runner["groups"][group]) and f not in excluded)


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
    _check_reused(code, "CODE")
    files = playwright_files(group)
    if not files:
        raise GuardError(f"Playwright {group}: no spec file left to run (see playwright_runner.excluded_specs).")
    path = Path(ex["playwright_api"]["path"])
    if not playwright_installed():
        raise GuardError(f"Playwright {group} is blocked on this machine: {path / 'node_modules'} is missing, and the agent "
                         "never installs dependencies in an external folder (user decision 2026-11-27).")
    out = output_dir(code)
    env = {"CLOUD": target.cloud, "REALM": target.realm, "SA_ID": target.service_account.id,
           "NAMESPACE": target.namespace, "CODE": code, "CI": "true", "PLAYWRIGHT_HTML_OPEN": "never", **_output_env(out)}
    env.update(_extra_env(extra or {}, runner["forbidden_env"], runner.get("forbidden_env_pattern")))
    # the suite folder is only read: a console reporter (the config's html reporter would write next to it) and
    # --output (test-results, .last-run.json) inside the agent's folder
    command = ["node", PLAYWRIGHT_CLI, "test", "--reporter=line", f"--output={out / ('results-' + group)}", *files]
    return ExecPlan("playwright", str(path), command, env, {"PRIVATE_KEY": "PEM content read from PRIVATE_KEY_PATH"}, writes, str(out),
                    label=f"playwright {group}", realm=target.realm, account=target.service_account.name)


PLAYWRIGHT_CLI = "node_modules/@playwright/test/cli.js"


def playwright_installed() -> bool:
    """The suite's own dependencies are present (they are never installed by the agent)."""
    return (Path(catalog.load("executors")["playwright_api"]["path"]) / PLAYWRIGHT_CLI).is_file()


def run(plan: ExecPlan, env: Mapping[str, str], *, allow_long: bool = False) -> int:
    """Start one external suite run. The approval gate comes first (rtpe_qa.auth: the key reaches the child only after
    it); then a live load-type step (duration set by the script: unknown, so long) is refused unless allow_long (user
    decision 2026-11-28: no long tests); the suite's own DRY_RUN rehearsal is not a load run."""
    from .auth import signing_key_path

    rehearsal = str(plan.env.get("DRY_RUN", "false")).lower() == "true"
    key_path = signing_key_path(plan.account, plan.realm, env, rehearsal=rehearsal)
    if plan.long and str(plan.env.get("DRY_RUN", "false")).lower() != "true":
        longrun.check(None, allow_long=allow_long, what=plan.label or " ".join(plan.command))
    if (plan.writes or plan.long) and str(plan.env.get("DRY_RUN", "false")).lower() != "true":
        pause.check_external(plan.realm, plan.label or plan.tool, writes=plan.writes, long=plan.long, smoke=plan.smoke)
    exe = plan.command[0]
    if shutil.which(exe) is None:
        raise GuardError(f"{exe} is not installed or not on PATH.")
    if plan.tool == "playwright" and not Path(plan.cwd).exists():
        raise GuardError(f"Suite folder not found: {plan.cwd}")
    out = Path(plan.out_dir)
    from .report import runs_dir

    if not out.resolve().is_relative_to(runs_dir().resolve()):
        raise GuardError(f"{plan.tool}: outputs must stay under {runs_dir()} (user decision 2026-11-27), got {out}.")
    (out / "tmp").mkdir(parents=True, exist_ok=True)
    child = dict(os.environ)
    child.update(plan.env)
    if plan.tool == "k6":
        child["PRIVATE_KEY_PATH"] = key_path
    else:
        child["PRIVATE_KEY"] = Path(key_path).read_text(encoding="utf-8")
    return subprocess.run(plan.command, cwd=plan.cwd, env=child).returncode


SERVICES = ("conversion", "dimension", "evaluation", "lookup", "prontoui", "uom")


def k6_operation_results(points: str | Path, target: Target) -> tuple[dict[str, dict], dict[str, int]]:
    """Per operation of the specs, the answers a live k6 run got, from its JSON output (one `http_reqs` point per
    request; tags carry method, url and status, never headers): count, statuses and the last status. Verdict: pass when
    the last answer was a 2xx (earlier 'not yet' answers of a step that waits for propagation are expected), absent when a
    read only ever answered 404 (the suite checks that an object does not exist before creating it: no verdict), else
    fail. Token requests are not RTPE operations; requests no operation matches are returned apart."""
    import json

    from . import openapi

    bases = sorted(((target.service_base_url(s), s) for s in SERVICES), key=lambda b: -len(b[0]))
    per: dict[str, dict] = {}
    unmatched: dict[str, int] = {}
    for line in Path(points).read_text(encoding="utf-8").splitlines():
        if '"http_reqs"' not in line:
            continue
        try:
            point = json.loads(line)
        except ValueError:
            continue
        if point.get("type") != "Point" or point.get("metric") != "http_reqs":
            continue
        tags = (point.get("data") or {}).get("tags") or {}
        url, method = str(tags.get("url") or ""), str(tags.get("method") or "")
        if url.startswith(target.auth_url):
            continue
        try:
            status = int(tags.get("status") or 0)
        except ValueError:
            status = 0
        found = next(((b, s) for b, s in bases if url.startswith(b + "/")), None)
        path = url[len(found[0]):].split("?", 1)[0] if found else url.split("?", 1)[0]
        op = openapi.match_concrete(found[1], method, path) if found else None
        if op is None:
            unmatched[f"{method} {path}"] = unmatched.get(f"{method} {path}", 0) + 1
            continue
        entry = per.setdefault(op.key, {"count": 0, "statuses": {}, "last": None, "method": op.method})
        entry["count"] += 1
        entry["statuses"][str(status)] = entry["statuses"].get(str(status), 0) + 1
        entry["last"] = status
    for entry in per.values():
        if entry["method"] == "GET" and set(entry["statuses"]) == {"404"}:
            entry["verdict"] = "absent"  # only 'not there yet' answers (a check before the create): proves nothing either way
        else:
            entry["verdict"] = "pass" if isinstance(entry["last"], int) and 200 <= entry["last"] < 300 else "fail"
    return dict(sorted(per.items())), unmatched
