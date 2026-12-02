"""Recipes: functional / e2e / regression scenarios written as YAML and executed through the GenericClient,
so every step passes the same guards (dry run, realm/tier/account, run-tag ownership, no bulk operations).

Format (see recipes/*.yaml):
  name, description, suite (smoke|functional|e2e|...), dataset (optional), writes (bool)
  types (optional): test types it serves in the matrix (default: from the suite)
  keep_going (optional): a failed step does not stop the run, unless the step is `critical: true`
  contract (optional): every 2xx JSON response is also checked against the spec (differences are warnings)
  vars:   {NAME: "${tag}_X", ...}           templating: ${tag} ${today} ${var} ${capture} ${param.<name>}
  steps:
    - id: create_dim
      call: dimension.createDimension       # service.operationId
      path / query / headers / body          # body: JSON, or a string for text/plain, or an object for a form
      expect: {status: [201], max_ms: 3000, json: [{path: "a.b[0].c", equals: "7"} | {exists: ...} | {contains: ...}]}
      capture: {dim_id: "id"}                # extractor syntax of rtpe_qa.sweep.extract ("$" = the whole body;
                                             # a list = the first expression that resolves)
      retry: {attempts: 10, delay_s: 3}      # until expect passes (eventual consistency)
      cleanup: {call: ..., path: ..., expect: {status: [204, 404]}}   # registered when the step succeeds
      for_each: {node: [1, 2, 3]}            # repeat the step for each value
      critical: true                         # with keep_going: stop the run when this step fails
    - wait: 2
Cleanups always run (reverse order), also when a step fails or the run is interrupted.
Generated recipes (recipes/lifecycle-*.yaml) come from catalog/lifecycles.yaml: `rtpe-qa recipe generate`.
"""

from __future__ import annotations

import copy
import re
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml

from . import catalog
from .generic import GenericClient, PlannedCall
from .sweep import Resolver, Unresolved, extract
from .target import GuardError

_VAR = re.compile(r"\$\{([^}]+)\}")


class RecipeError(Exception):
    pass


def recipes_dir() -> Path:
    return catalog.root() / "recipes"


def list_recipes() -> list[dict[str, Any]]:
    out = []
    for path in sorted(recipes_dir().glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        out.append({"file": path.name, **{k: data.get(k) for k in ("name", "suite", "dataset", "writes", "description", "blocked")}})
    return out


def load_recipe(name_or_path: str) -> dict[str, Any]:
    path = Path(name_or_path)
    if not path.exists():
        path = recipes_dir() / (name_or_path if name_or_path.endswith(".yaml") else f"{name_or_path}.yaml")
    if not path.exists():
        raise RecipeError(f"Recipe {name_or_path!r} not found in {recipes_dir()}.")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    for key in ("name", "suite", "steps"):
        if key not in data:
            raise RecipeError(f"Recipe {path.name}: missing {key!r}.")
    return data


def recipe_datasets(recipe: dict[str, Any]) -> list[str]:
    """The datasets a recipe can read (`datasets`: alternatives, the first is the default), or []."""
    return list(recipe.get("datasets") or ([recipe["dataset"]] if recipe.get("dataset") else []))


def blocked_for(recipe: dict[str, Any], account: str | None = None, realm: str | None = None) -> str | None:
    """Why the recipe never runs live for this account and realm, or None. `unblocked_for` ([{account, realm}]) lifts a
    block where the finding behind it was verified absent (conversion-delete-currency-500 reproduction, 2026-11-28)."""
    reason = recipe.get("blocked")
    if not reason:
        return None
    if any(e.get("account") == account and e.get("realm") == realm for e in recipe.get("unblocked_for") or []):
        return None
    allowed = ", ".join(f"{e['account']} ({e['realm']})" for e in recipe.get("unblocked_for") or [])
    return reason + (f" Runs only with: {allowed}." if allowed else "")


def unblocked_note(recipe: dict[str, Any]) -> str | None:
    entries = recipe.get("unblocked_for") or []
    if not recipe.get("blocked") or not entries:
        return None
    return "runs only with " + ", ".join(f"{e['account']} ({e['realm']})" for e in entries) + " (blocked elsewhere by a finding)"


def dataset_for(recipe: dict[str, Any], service_account: str | None = None) -> str | None:
    """The dataset the recipe reads for this account: the first alternative an explicitly chosen account holds, else
    the default. An account holding none of them is then refused by the target resolution."""
    options = recipe_datasets(recipe)
    if not options:
        return None
    if service_account:
        from .target import load_service_accounts

        for account in load_service_accounts().values():
            if service_account in (account.name, account.id):
                return next((ds for ds in options if ds in account.datasets), options[0])
    return options[0]


def account_gap(recipe: dict[str, Any], account: Any) -> str | None:
    """Why the account (a ServiceAccount resolved for the realm, or a name) cannot run the recipe, or None: the
    recipe's own account_gap (catalog/lifecycles.yaml) or a service it calls that the account may not call there
    (catalog/service-accounts.yaml by_realm.denied_services)."""
    name = getattr(account, "name", account)
    gap = recipe.get("account_gap") or {}
    if name in (gap.get("accounts") or []):
        from .target import needs_approval

        asks = [a for a in gap["use"] if needs_approval(a)]
        return (f"account gap: {name} answers {gap['answer']} ({gap.get('evidence', 'catalog/lifecycles.yaml')}); "
                f"run it with --service-account {' or '.join(gap['use'])}"
                + (f" ({', '.join(asks)}: only with the user's approval, --approval <id>)" if asks else ""))
    denied = dict(getattr(account, "denied", ()) or ())
    services = sorted({call.split(".", 1)[0] for call in recipe_calls(recipe)} & set(denied))
    if services:
        return f"account gap: {name} may not call {', '.join(services)} here ({'; '.join(denied[s] for s in services)})"
    return None


def recipe_calls(recipe: dict[str, Any]) -> list[str]:
    """Every service.operationId a recipe sends (steps and their cleanups)."""
    calls = []
    for step in recipe.get("steps") or []:
        if step.get("call"):
            calls.append(step["call"])
        if isinstance(step.get("cleanup"), dict) and step["cleanup"].get("call"):
            calls.append(step["cleanup"]["call"])
    return calls


@dataclass
class StepResult:
    step: str
    call: str
    url: str
    status: int | None
    elapsed_ms: float
    ok: bool
    detail: str = ""
    cleanup: bool = False


@dataclass
class RecipeRun:
    recipe: dict[str, Any]
    client: GenericClient
    resolver: Resolver
    live: bool
    context: dict[str, Any] = field(default_factory=dict)
    results: list[StepResult] = field(default_factory=list)
    cleanups: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    contract_warnings: list[tuple[str, list[str]]] = field(default_factory=list)

    # ------------------------------------------------------------------ templating

    def render(self, value: Any) -> Any:
        if isinstance(value, str):
            whole = _VAR.fullmatch(value)
            if whole:
                return self._lookup(whole.group(1))
            return _VAR.sub(lambda m: str(self._lookup(m.group(1))), value)
        if isinstance(value, list):
            return [self.render(v) for v in value]
        if isinstance(value, dict):
            return {self.render(k): self.render(v) for k, v in value.items()}
        return value

    def _lookup(self, name: str) -> Any:
        if name.startswith("param."):
            static, discover = self.resolver._rules()
            key = name[len("param."):]
            if key in static:
                return static[key]
            rule = discover.get(key)
            if rule and not rule.get("for_param"):  # read from the tenant (read-only) before it is used: e.g. the EC
                try:                                  # tenant's own currency, a value only (catalog/sweep.yaml ec-own)
                    return self.resolver._discover(key, rule)
                except Unresolved as exc:
                    raise RecipeError(f"${{{name}}}: {exc}") from exc
            raise RecipeError(f"${{{name}}}: the account {self.client.target.service_account.name} has no dataset value {key!r}.")
        if name not in self.context:
            raise RecipeError(f"${{{name}}} is not defined (vars, captures, tag, today).")
        return self.context[name]

    # ------------------------------------------------------------------ execution

    def start(self) -> None:
        tag = self.client.guard.run_tag if self.client.guard else None
        target = self.client.target
        reason = blocked_for(self.recipe, target.service_account.name, target.realm)
        if self.live and reason:
            raise GuardError(f"Recipe {self.recipe['name']} is blocked: {reason}")
        if self.recipe.get("writes") and not tag:
            raise GuardError(f"Recipe {self.recipe['name']} writes data: it needs a run tag.")
        self.context.update({"tag": tag or "NO_TAG", "today": date.today().isoformat()})
        for key, value in (self.recipe.get("vars") or {}).items():
            self.context[key] = self.render(value)

    def run(self, between: Callable[[bool], Any] | None = None) -> list[StepResult]:
        """between(completed): called after the steps and before the cleanups (a load on the run's own fixture);
        completed is False when a step stopped the run. Cleanups always run, also when `between` raises."""
        self.start()
        keep_going = bool(self.recipe.get("keep_going"))
        completed = True
        try:
            for step in self.recipe["steps"]:
                if not self._run_step(step) and (not keep_going or step.get("critical")):
                    completed = False
                    break
            if between is not None:
                between(completed)
        finally:
            self._run_cleanups()
        return self.results

    def _run_step(self, step: dict[str, Any]) -> bool:
        if "wait" in step:
            if self.live:
                time.sleep(float(step["wait"]))
            return True
        loops = step.get("for_each") or {}
        if loops:
            (var, values), = loops.items()
            for value in self.render(values):
                self.context[var] = value
                if not self._run_one(step):
                    return False
            return True
        return self._run_one(step)

    def _plan(self, spec: dict[str, Any]) -> PlannedCall:
        service, _, op_id = spec["call"].partition(".")
        return self.client.plan(
            service,
            op_id,
            path=self.render(spec.get("path") or {}),
            query=self.render(spec.get("query") or {}),
            headers=self.render(spec.get("headers") or {}),
            body=self.render(copy.deepcopy(spec["body"])) if "body" in spec else None,
        )

    def _run_one(self, step: dict[str, Any], *, is_cleanup: bool = False) -> bool:
        name = step.get("id") or step["call"]
        try:
            planned = self._plan(step)
            if planned.disruptive and self.recipe.get("suite") != "heavy":
                raise GuardError(f"{planned.operation.key} is disruptive: it runs only in heavy recipes (user decision "
                                 "2026-11-27), whatever the account.")
            expect = self.render(step.get("expect") or {})
        except (GuardError, RecipeError, KeyError, Exception) as exc:  # noqa: BLE001 - report every refusal
            self.results.append(StepResult(name, step.get("call", ""), "", None, 0.0, False, f"refused: {exc}", is_cleanup))
            return False
        if not self.live:
            self.results.append(StepResult(name, step["call"], planned.describe(), None, 0.0, True, "planned", is_cleanup))
            self._dry_captures(step, planned)
            if step.get("cleanup") and not is_cleanup:
                self.cleanups.append((f"cleanup {name}", step["cleanup"]))
            return True
        retry = step.get("retry") or {}
        attempts = int(retry.get("attempts", 1))
        detail, status, elapsed, ok, passed_expect = "", None, 0.0, False, False
        wrote = False  # a write answered 2xx: the object may exist even when the expectations failed
        for attempt in range(1, attempts + 1):
            res, note = self._send(planned, is_cleanup)
            if res is None:
                detail, status, elapsed = note, None, 0.0
            else:
                status, elapsed = res.status, res.elapsed_ms
                wrote = wrote or (planned.kind != "read" and 200 <= res.status < 300)
                problems = check_expect(expect, res, default_status=_default_status(planned))
                if not problems:
                    passed_expect = ok = True
                    detail = "; ".join(d for d in (f"attempt {attempt}" if attempt > 1 else "", note) if d)
                    try:
                        self._captures(step, res.data)
                    except RecipeError as exc:  # the object exists (its cleanup is registered) but the step failed
                        ok = False
                        detail = (detail + "; " if detail else "") + str(exc)
                    if self.recipe.get("contract") and not is_cleanup:
                        drift = check_response_contract(planned, res)
                        if drift:
                            self.contract_warnings.append((name, drift))
                            detail = (detail + "; " if detail else "") + "contract: " + "; ".join(drift[:3])
                    break
                detail = "; ".join(problems) + f" | {res.body[:200]}"
            if attempt < attempts:
                time.sleep(float(retry.get("delay_s", 2)))
        self.results.append(StepResult(name, step["call"], planned.url, status, elapsed, ok, detail, is_cleanup))
        if (passed_expect or wrote) and step.get("cleanup") and not is_cleanup:  # qa2 2026-11-28: 201 where 200 was expected
            self.cleanups.append((f"cleanup {name}", step["cleanup"]))
        return ok

    def _send(self, planned: PlannedCall, is_cleanup: bool) -> tuple[Any, str]:
        """One request -> (result or None, note). A cleanup that gets no HTTP answer (a transport error such as a stale
        keep-alive connection, qa2 2026-11-28) is sent once more on a new connection, in the same run: the object is
        still this run's own. If the first request did reach the service, the second answers 404 (accepted)."""
        try:
            return self.client.call(planned, max_chars=400), ""
        except httpx.TransportError as exc:
            if not is_cleanup:
                return None, type(exc).__name__
            first = type(exc).__name__
            self.client.http.close()
            try:
                return self.client.call(planned, max_chars=400), f"{first}, sent again on a new connection"
            except httpx.HTTPError as again:
                return None, f"{first}, then {type(again).__name__} on a new connection"
        except httpx.HTTPError as exc:
            return None, type(exc).__name__

    def _captures(self, step: dict[str, Any], data: Any) -> None:
        for var, expr in (step.get("capture") or {}).items():
            options = [str(self.render(o)) for o in (expr if isinstance(expr, list) else [expr])]  # first that resolves wins
            for i, option in enumerate(options):
                try:
                    self.context[var] = extract(data, option)
                    break
                except Unresolved as exc:
                    if i == len(options) - 1:
                        raise RecipeError(f"capture {var} ({' | '.join(options)}): {exc}") from exc

    def _dry_captures(self, step: dict[str, Any], planned: PlannedCall) -> None:
        from .generic import is_create

        for var in (step.get("capture") or {}):
            placeholder = f"DRYRUN-{step.get('id', 'step')}-{var}"
            self.context[var] = placeholder
            if is_create(planned.operation):
                self.client.owned_ids.add(placeholder)  # stands for the id this run's create returns

    def _run_cleanups(self) -> None:
        while self.cleanups:
            name, spec = self.cleanups.pop()
            self._run_one({**spec, "id": name}, is_cleanup=True)


def _default_status(planned: PlannedCall) -> tuple[int, ...]:
    from .openapi import success_statuses

    return success_statuses(planned.operation)


def check_response_contract(planned: PlannedCall, res: Any) -> list[str]:
    """Differences between a 2xx JSON response and the spec (reported as warnings, never as failures), minus the ones
    catalog/verified-behavior.yaml documents (`contract` rules)."""
    from .schema import check_response
    from .sweep import undocumented

    if not 200 <= res.status < 300 or res.data is None:
        return []
    return undocumented(planned.operation, check_response(planned.operation, res.status, res.data))


def check_expect(expect: dict[str, Any], res: Any, *, default_status: tuple[int, ...]) -> list[str]:
    problems = []
    statuses = tuple(expect.get("status") or default_status)
    if res.status not in statuses:
        problems.append(f"status {res.status}, expected {list(statuses)}")
        return problems
    if "max_ms" in expect and res.elapsed_ms > float(expect["max_ms"]):
        problems.append(f"{res.elapsed_ms:.0f} ms > {expect['max_ms']} ms")
    for rule in expect.get("json") or []:
        path = rule["path"]
        try:
            value = extract(res.data, path)
        except Unresolved as exc:
            if rule.get("absent"):
                continue
            problems.append(f"{path}: {exc}")
            continue
        if "equals" in rule and str(value) != str(rule["equals"]):
            try:
                if float(value) != float(rule["equals"]):
                    problems.append(f"{path} = {value!r}, expected {rule['equals']!r}")
            except (TypeError, ValueError):
                problems.append(f"{path} = {value!r}, expected {rule['equals']!r}")
        if "contains" in rule and str(rule["contains"]) not in str(value):
            problems.append(f"{path} = {value!r} does not contain {rule['contains']!r}")
        if rule.get("absent"):
            problems.append(f"{path} present, expected absent")
    return problems


def summarize(run: RecipeRun) -> str:
    lines = [f"Recipe {run.recipe['name']} ({run.recipe['suite']}) - {'LIVE' if run.live else 'DRY RUN'}"]
    for r in run.results:
        mark = "ok  " if r.ok else "FAIL"
        if not run.live:
            mark = "plan" if r.ok else "FAIL"
        prefix = "  ~ " if r.cleanup else "  "
        status = r.status if r.status is not None else "-"
        lines.append(f"{prefix}{mark} {r.step:<28} {status!s:>4} {r.elapsed_ms:>7.0f} ms  {r.url if not run.live else r.call}")
        if r.detail and r.detail != "planned":
            lines.append(f"        {r.detail[:300]}")
    main = [r for r in run.results if not r.cleanup]
    clean = [r for r in run.results if r.cleanup]
    lines.append(
        f"\n{sum(r.ok for r in main)}/{len(main)} steps ok, {sum(r.ok for r in clean)}/{len(clean)} cleanups ok."
    )
    if run.contract_warnings:
        lines.append(f"{len(run.contract_warnings)} responses differ from the spec (contract warnings, not failures): "
                     + ", ".join(step for step, _ in run.contract_warnings[:10]))
    if run.live and any(not r.ok for r in clean):
        tag = run.client.guard.run_tag if run.client.guard else "<run tag>"
        lines.append(f"A cleanup failed: objects of this run may remain. Check with `rtpe-qa leftovers --run-tag {tag}` "
                     "(read-only) and report them; a later run deletes them only with the user's approval of that "
                     "specific cleanup (user decision 2026-11-27).")
    return "\n".join(lines)


def passed(run: RecipeRun) -> bool:
    return all(r.ok for r in run.results)
