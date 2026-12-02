"""Legacy k6 scripts (tools/k6) as executors of the agent, with the same guards as the other runners.

- Dry run is the default: the plan (realm, account, CODE, command, environment names) is printed; k6 starts only
  with --live.
- Credentials only through the child environment: PRIVATE_KEY (the path from PRIVATE_KEY_PATH; the scripts open it)
  or TOKEN (an access token the agent requests at run time). Never on the command line, never printed.
- catalog/executors.yaml destructive_scripts: bulk_never is always refused; by_code_only runs only as the cleanup of a
  creator in the same invocation, with that invocation's new CODE; modifies_existing_data only when every name comes
  from CODE (objects of this run). A writer whose naming variables default to fixed names is refused (name_problem).
- Objects are named from CODE = a new run tag (QA<yyyymmddHHMM><4>), so writes can never hit a cataloged dataset;
  the scripts' naming variables (DIM_NAME, PRICING_METHOD, ...) cannot be overridden. --run-tag of an earlier run is
  only for scripts that read (user decision 2026-11-27: objects of earlier runs are existing data).
- The cleanup of every creator runs at the end, in reverse order, also when a step fails.
- Script facts (operations, env, hosts) come from catalog/suite-routes.yaml (rtpe-qa inventory); classification
  and guard data from catalog/legacy-k6.yaml.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from . import catalog, inventory, longrun, openapi, pause
from .executors import ExecPlan
from .protected import RUN_TAG_RE, ProtectedDataError, new_run_tag
from .target import GuardError, Target

CATALOGED = ("dataset1", "dataset2", "dataset3", "companyp-default")
SUITE_STRENGTH = ("heavy", "customer_like", "performance", "load", "soak", "spike", "e2e", "functional", "smoke", "health")


@dataclass(frozen=True)
class Script:
    name: str
    types: tuple[str, ...]
    suite: str | None
    dataset: str | None
    data: str
    code: str | None
    credential: str | None
    realms: tuple[str, ...]
    namespace: str | None
    account: str | None
    cleanup: str | None
    role: str | None
    limits: dict[str, float]
    blocked: str | None
    facts: dict[str, Any]

    @property
    def ops(self) -> tuple[str, ...]:
        return tuple(self.facts.get("ops") or ())

    @property
    def writes(self) -> bool:
        return self.data != "read"

    @property
    def cataloged_dataset(self) -> str | None:
        return self.dataset if self.dataset in CATALOGED else None


def _catalog() -> dict[str, Any]:
    return catalog.load("legacy-k6")


def scripts() -> dict[str, Script]:
    facts = inventory.entries("k6_legacy")
    out = {}
    for name, raw in (_catalog().get("scripts") or {}).items():
        out[name] = Script(
            name=name,
            types=tuple(raw.get("types") or ()),
            suite=raw.get("suite"),
            dataset=raw.get("dataset"),
            data=raw.get("data", "read"),
            code=raw.get("code"),
            credential=raw.get("credential"),
            realms=tuple(raw.get("realms") or ()),
            namespace=raw.get("namespace"),
            account=raw.get("account"),
            cleanup=raw.get("cleanup"),
            role=raw.get("role"),
            limits=dict(raw.get("limits") or {}),
            blocked=raw.get("blocked"),
            facts=facts.get(name) or {},
        )
    return out


def flows() -> dict[str, list[str]]:
    return {name: list(steps) for name, steps in (_catalog().get("flows") or {}).items()}


def blocked_flows() -> dict[str, str]:
    return dict(_catalog().get("blocked_flows") or {})


def name_problem(script: Script) -> str | None:
    """Why a writer's objects are not named from CODE (None when they are). From the scan: CODE must be read and every
    object-naming variable must default to a CODE-built name (name_env), else the script would write or delete
    objects with fixed names, i.e. existing data."""
    if not script.writes:
        return None
    if script.code not in ("sets", "reads"):
        return "its object names do not come from CODE"
    if "CODE" not in (script.facts.get("env") or ()):
        return "it never reads CODE, so its object names cannot come from the run tag"
    literal = sorted(v for v, kind in (script.facts.get("name_env") or {}).items() if kind == "literal")
    if literal:
        return f"its object names come from {', '.join(literal)} with a fixed default, not from CODE"
    return None


def root() -> Path:
    return inventory.root_of("k6_legacy")


def destructive_class(name: str) -> str | None:
    """bulk_never | by_code_only | modifies_existing_data, from catalog/executors.yaml destructive_scripts."""
    for kind, patterns in (catalog.load("executors").get("destructive_scripts") or {}).items():
        for pattern in patterns:
            if pattern.startswith("tools/k6/") and fnmatch.fnmatch(name, pattern.removeprefix("tools/k6/")):
                return kind
    return None


def resolve_names(items: list[str]) -> list[str]:
    """Script paths and flow names -> ordered script list (a flow expands to its steps)."""
    known, named_flows = scripts(), flows()
    out: list[str] = []
    for item in items:
        if item in blocked_flows():
            raise GuardError(f"Flow {item} is blocked: {blocked_flows()[item]} (catalog/legacy-k6.yaml).")
        if item in named_flows:
            out.extend(named_flows[item])
            continue
        name = item.replace("\\", "/").removeprefix("tools/k6/")
        if name not in known:
            close = sorted(n for n in known if Path(name).name in n)[:5]
            hint = f" Did you mean: {', '.join(close)}?" if close else " See `rtpe-qa k6-legacy list`."
            raise GuardError(f"{item!r} is not a cataloged legacy k6 script or flow (catalog/legacy-k6.yaml).{hint}")
        out.append(name)
    return out


def sequence_suite(names: list[str]) -> str:
    known = scripts()
    suites = {known[n].suite for n in names if known[n].suite}
    for suite in SUITE_STRENGTH:
        if suite in suites:
            return suite
    return "health"


def sequence_dataset(names: list[str]) -> str | None:
    known = scripts()
    found = {known[n].cataloged_dataset for n in names} - {None}
    if len(found) > 1:
        raise GuardError(f"These scripts read different datasets ({', '.join(sorted(found))}): run them separately.")
    return next(iter(found), None)


def check_script(script: Script, target: Target) -> list[str]:
    """Raise when the agent must not run the script on this target; return notes for the plan."""
    if script.blocked:
        raise GuardError(f"{script.name} is blocked: {script.blocked} (catalog/legacy-k6.yaml).")
    if not script.facts:
        raise GuardError(f"{script.name} is not in catalog/suite-routes.yaml: run `rtpe-qa inventory --refresh`.")
    kind = destructive_class(script.name)
    if kind == "bulk_never" or script.data == "bulk":
        raise ProtectedDataError(f"{script.name} deletes or rewrites whole collections: never run (destructive_scripts.bulk_never).")
    if kind == "modifies_existing_data" and script.code not in ("sets", "reads"):
        raise ProtectedDataError(f"{script.name} modifies objects it cannot prove it owns (no CODE): refused.")
    problem = name_problem(script)
    if problem:
        raise ProtectedDataError(f"{script.name} refused: {problem} (it would write or delete existing objects).")
    if script.credential is None:
        raise GuardError(f"{script.name} takes no credential from the environment: refused.")
    if script.writes and target.tier != "safe":
        raise GuardError(f"{script.name} writes data: only in safe realms (qa1, qa2).")
    if script.suite == "heavy" and target.suite != "heavy":
        raise GuardError(f"{script.name} is heavy/destructive: it needs an EC account (qa2), --service-account rtpe-ec|rtpe-ec2|rtpe-ec3.")
    if script.realms and target.realm not in script.realms:
        raise GuardError(f"{script.name} hard-codes the hosts of {', '.join(script.realms)}: it cannot target {target.realm}.")
    if script.namespace and target.namespace != script.namespace:
        raise GuardError(f"{script.name} always calls the {script.namespace} hosts: pass --namespace {script.namespace}.")
    if script.account and target.service_account.name != script.account:
        raise GuardError(f"{script.name} hard-codes the service account {script.account}: pass --service-account {script.account}.")
    if script.cataloged_dataset and script.cataloged_dataset not in target.service_account.datasets:
        raise GuardError(f"{script.name} reads {script.cataloged_dataset}, which {target.service_account.name} does not hold.")
    notes = []
    if kind == "by_code_only":
        notes.append("deletes only objects named with CODE = run tag (destructive_scripts.by_code_only)")
    bad = [op for op in script.ops if _op_flag(op)]
    if bad:
        notes.append(f"tenant-wide operations: {', '.join(bad)} (EC account)")
    return notes


def _op_flag(key: str) -> bool:
    service, _, op_id = key.partition(".")
    try:
        op = openapi.find(service, op_id)
    except KeyError:
        return False
    return bool(openapi.is_forbidden(op) or openapi.is_disruptive(op))


def check_extra_env(names: list[str], extra: Mapping[str, str]) -> dict[str, str]:
    cfg = _catalog()["runner"]
    known = scripts()
    reserved = {k.upper() for k in cfg["agent_env"]}
    writers = any(known[n].writes for n in names)
    out = {}
    for key, value in extra.items():
        if key.upper() in reserved:
            raise GuardError(f"{key} is set by the agent; do not pass it with --env.")
        if writers and not re.fullmatch(cfg["writer_knobs"], key):
            raise GuardError(f"{key}: scripts that write only accept tuning knobs (rate, duration, sizes, retries) in --env.")
        if re.search(cfg["reader_forbidden"], key):
            raise GuardError(f"{key} names objects: the agent does not let --env choose object names.")
        for name in names:
            limit = known[name].limits.get(key)
            if limit is not None:
                try:
                    if float(value) > float(limit):
                        raise GuardError(f"{key}={value} is above the dataset limit {limit} for {name}.")
                except ValueError:
                    raise GuardError(f"{key} must be a number.") from None
        out[key] = value
    return out


@dataclass
class LegacyPlan:
    target: Target
    run_tag: str
    reused_tag: bool
    steps: list[ExecPlan]
    cleanups: list[ExecPlan]
    notes: list[str] = field(default_factory=list)

    def describe(self) -> str:
        lines = [f"run tag (CODE)   : {self.run_tag}" + (" (reused)" if self.reused_tag else " (new)")]
        for i, step in enumerate(self.steps, 1):
            lines.append(f"\nstep {i}\n{step.describe()}")
        for i, step in enumerate(self.cleanups, 1):
            lines.append(f"\ncleanup {i} (always runs, reverse order)\n{step.describe()}")
        for note in self.notes:
            lines.append(f"  guard: {note}")
        return "\n".join(lines)


def _exec_plan(script: Script, target: Target, run_tag: str, extra: Mapping[str, str]) -> ExecPlan:
    from .executors import _output_env, output_dir

    env = {"CLOUD": target.cloud, "REALM": target.realm, "NAMESPACE": target.namespace,
           "SERVICE_ACCOUNT_ID": target.service_account.id}
    if script.code:
        env["CODE"] = run_tag
    env.update(extra)
    out = output_dir(run_tag)
    env.update(_output_env(out))
    if script.credential == "key":
        secret = {"PRIVATE_KEY": "path of the signing key, from PRIVATE_KEY_PATH"}
    else:
        service = (script.credential or "").partition(":")[2]
        secret = {"TOKEN": f"{service} access token requested at run time"}
    # k6 runs from the agent's outputs folder with the absolute script path: open() and imports resolve next to the
    # script, anything the script writes (handleSummary) lands under runs/ (user decision 2026-11-27)
    return ExecPlan("k6-legacy", str(out), ["k6", "run", str(root() / script.name)], env, secret, script.writes, str(out),
                    long=longrun.is_load_type(script.types), label=script.name, realm=target.realm,
                    smoke="smoke" in script.types and not longrun.is_load_type(script.types),
                    account=target.service_account.name)


def plan(target: Target, items: list[str], *, run_tag: str | None = None, extra: Mapping[str, str] | None = None) -> LegacyPlan:
    """run_tag: CODE of an earlier run, only for scripts that read its data. Writers and cleanups always run with the new
    CODE of this invocation; a cleanup runs only as the cleanup of a creator in the same invocation (user decision
    2026-11-27: objects of earlier runs are existing data, never written or deleted)."""
    names = resolve_names(items)
    known = scripts()
    reused = run_tag is not None
    if reused and not RUN_TAG_RE.fullmatch(run_tag):
        raise GuardError(f"Invalid run tag {run_tag!r}: expected QA<yyyymmddHHMM><4 chars>.")
    tag = run_tag or new_run_tag()
    extra = check_extra_env(names, extra or {})
    notes: list[str] = []
    created = False
    steps: list[str] = []
    cleanups: list[str] = []  # registration order; run in reverse
    explicit: list[str] = []
    for name in names:
        script = known[name]
        notes += [f"{name}: {n}" for n in check_script(script, target)]
        if reused and script.writes:
            raise GuardError(f"{name} writes or deletes data, so it never takes --run-tag: objects of earlier runs are "
                             "existing data; it runs with the new CODE of its invocation (user decision 2026-11-27).")
        if script.role == "cleanup":  # listed explicitly: allowed only as the cleanup of a creator of this invocation
            explicit.append(name)
            continue
        if script.code == "sets":
            created = True
        if script.code == "reads" and not created and (script.writes or not reused):
            raise GuardError(
                f"{name} uses data created with the same CODE. Run it after its creator in the same invocation (a flow: "
                f"{', '.join(f for f, flow in flows().items() if name in flow) or 'see catalog/legacy-k6.yaml'})"
                + ("." if script.writes else " or, to read an earlier run's data, with --run-tag of that run.")
            )
        if script.data == "own" and not script.cleanup:
            raise GuardError(f"{name} creates data and has no cleanup script: refused (the agent always cleans up).")
        if script.cleanup and script.cleanup != "self" and script.cleanup not in cleanups:
            cleanups.append(script.cleanup)
        steps.append(name)
    for name in explicit:
        if name not in cleanups:
            creators = sorted(n for n, s in known.items() if s.cleanup == name)
            raise GuardError(f"{name} deletes data: it runs only as the cleanup of {', '.join(creators) or 'its creator'} in the "
                             "same invocation (same new CODE). Objects of earlier runs are existing data: never deleted.")
    for name in cleanups:
        notes += [f"{name}: {n}" for n in check_script(known[name], target)]
    if not steps and not cleanups:
        raise GuardError("Nothing to run.")
    return LegacyPlan(target, tag, reused, [_exec_plan(known[n], target, tag, extra) for n in steps],
                      [_exec_plan(known[n], target, tag, {}) for n in reversed(cleanups)], notes)


_TOKEN_NOTE = re.compile(r"^(\w+) access token")


def run(plan_: LegacyPlan, env: Mapping[str, str], *, token_for=None, k6: str = "k6", allow_long: bool = False) -> int:
    """Run the steps (stop at the first failure), then every cleanup. Returns the worst exit code. The approval gate
    comes first (rtpe_qa.auth: the key and the tokens reach a script only after it). A sequence with a load-type script
    (its duration is set by the script: unknown, so long) is refused before anything starts unless allow_long (user
    decision 2026-11-28: no long tests), so a cleanup is never blocked after its creator ran."""
    from .auth import authorize, signing_key_path

    account, realm = plan_.target.service_account.name, plan_.target.realm
    needs_key = any("PRIVATE_KEY" in s.secret_env for s in plan_.steps + plan_.cleanups)
    key_path = signing_key_path(account, realm, env) if needs_key else None
    if not needs_key:
        authorize(account, realm)  # the scripts get tokens only (token_for); the gate still comes before any of them
    long = [s.label or s.command[-1] for s in plan_.steps + plan_.cleanups if s.long]
    if long:
        longrun.check(None, allow_long=allow_long, what="k6-legacy " + ", ".join(long))
    for s in plan_.steps + plan_.cleanups:  # all checked before anything starts: a cleanup is never blocked after its creator
        pause.check_external(plan_.target.realm, f"k6-legacy {s.label}", writes=s.writes, long=s.long, smoke=s.smoke)
    if shutil.which(k6) is None:
        raise GuardError("k6 is not installed or not on PATH.")
    if not root().is_dir():
        raise GuardError(f"Legacy k6 folder not found: {root()}")
    from .report import runs_dir

    for step in plan_.steps + plan_.cleanups:
        if not Path(step.out_dir).resolve().is_relative_to(runs_dir().resolve()):
            raise GuardError(f"k6 outputs must stay under {runs_dir()} (user decision 2026-11-27), got {step.out_dir}.")
        (Path(step.out_dir) / "tmp").mkdir(parents=True, exist_ok=True)

    def child_env(step: ExecPlan) -> dict[str, str]:
        child = dict(os.environ)
        child.update(step.env)
        if "PRIVATE_KEY" in step.secret_env:
            child["PRIVATE_KEY"] = key_path  # the legacy scripts open() this path
        if "TOKEN" in step.secret_env:
            if token_for is None:
                raise GuardError("This script needs an access token: no token provider.")
            child["TOKEN"] = token_for(_TOKEN_NOTE.match(step.secret_env["TOKEN"]).group(1))
        return child

    worst = 0
    try:
        for step in plan_.steps:
            code = subprocess.run([k6, *step.command[1:]], cwd=step.cwd, env=child_env(step)).returncode
            worst = max(worst, code)
            if code != 0:
                break
    finally:
        for step in plan_.cleanups:
            code = subprocess.run([k6, *step.command[1:]], cwd=step.cwd, env=child_env(step)).returncode
            worst = max(worst, code)
    return worst


def format_list() -> str:
    lines = []
    for name, script in sorted(scripts().items()):
        status = f"BLOCKED: {script.blocked}" if script.blocked else (
            f"suite={script.suite} data={script.data}" + (f" code={script.code}" if script.code else "")
            + (f" dataset={script.dataset}" if script.cataloged_dataset else ""))
        lines.append(f"{name:<74} {','.join(script.types) or '-':<22} {len(script.ops):>2} ops  {status}")
    lines.append("\nFlows (one new CODE, cleanups always run at the end):")
    for name, steps in flows().items():
        lines.append(f"  {name:<22} {' -> '.join(steps)}")
    for name, why in blocked_flows().items():
        lines.append(f"  {name:<22} BLOCKED: {why}")
    return "\n".join(lines)
