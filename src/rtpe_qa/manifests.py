"""Component manifests (components/*.yaml): one business action each, layer L1 of docs/design.md.

A manifest names the operations of the action, what it needs and leaves behind, whether it is destructive or
safe in production, the component that undoes it, and the EXISTING executors that implement it. validate()
checks every reference against the code and the catalogs, and that each executor really sends one of the
component's operations, so the manifests cannot drift from what exists.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from . import catalog, openapi

SERVICES = ("conversion", "dimension", "evaluation", "lookup", "prontoui", "uom", "all")
REQUIRED = ("name", "service", "description", "operations", "inputs", "outputs", "requires", "produces",
            "destructive", "prod_safe", "cleanup", "executor")
EXECUTOR_KINDS = ("agent", "python", "recipe", "load", "call", "k6_modern", "k6_legacy", "playwright", "tool")
AGENT_COMMANDS = ("health", "eval-smoke", "probe-lookup", "sweep", "security")


@dataclass(frozen=True)
class Component:
    name: str
    service: str
    description: str
    operations: tuple[str, ...]
    requires: tuple[str, ...]
    produces: tuple[str, ...]
    destructive: bool
    prod_safe: bool
    cleanup: str | None
    executor: dict[str, tuple[str, ...]]
    file: str
    raw: dict[str, Any]
    blocked: str | None = None  # why the agent never runs this business action (then executor may be empty)

    @property
    def writes(self) -> bool:
        return any(_kind(op) != "read" for op in self.operations)


def folder() -> Path:
    return catalog.root() / "components"


def _kind(key: str) -> str:
    service, _, op_id = key.partition(".")
    return openapi.classify(openapi.find(service, op_id))


def _as_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    return tuple(value) if isinstance(value, list) else (str(value),)


@lru_cache(maxsize=None)
def load_all() -> dict[str, Component]:
    out = {}
    for path in sorted(folder().glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        executor = {k: _as_tuple(v) for k, v in (raw.get("executor") or {}).items()}
        out[raw.get("name") or path.stem] = Component(
            name=raw.get("name") or path.stem,
            service=raw.get("service", ""),
            description=(raw.get("description") or "").strip(),
            operations=_as_tuple(raw.get("operations")),
            requires=_as_tuple(raw.get("requires")),
            produces=_as_tuple(raw.get("produces")),
            destructive=bool(raw.get("destructive")),
            prod_safe=bool(raw.get("prod_safe")),
            cleanup=raw.get("cleanup"),
            executor=executor,
            file=path.name,
            raw=raw,
            blocked=raw.get("blocked"),
        )
    return out


def components_by_operation() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for name, comp in load_all().items():
        for op in comp.operations:
            out.setdefault(op, []).append(name)
    return out


def _recipe_steps(name: str) -> dict[str, set[str]]:
    """recipe step id -> operations it sends (step call; '<id>.cleanup' -> the cleanup call)."""
    from .recipe import load_recipe

    data = load_recipe(name)
    out: dict[str, set[str]] = {}
    for step in data["steps"]:
        if "id" in step and "call" in step:
            out[step["id"]] = {step["call"]}
            if isinstance(step.get("cleanup"), dict):
                out[f"{step['id']}.cleanup"] = {step["cleanup"]["call"]}
    return out


def executor_operations(kind: str, ref: str) -> set[str] | None:
    """Operations an executor reference sends (None = a module, not checked). Raises KeyError when it does not exist."""
    from . import coverage, inventory, legacy

    if kind == "agent":
        if ref not in AGENT_COMMANDS:
            raise KeyError(f"unknown agent command {ref!r} (known: {', '.join(AGENT_COMMANDS)})")
        return set(coverage.asset(ref).ops)
    if kind == "python":
        importlib.import_module(ref)
        return None
    if kind == "recipe":
        name, _, step = ref.partition("#")
        steps = _recipe_steps(name)
        if not step:
            return set().union(*steps.values()) if steps else set()
        if step not in steps:
            raise KeyError(f"recipe {name} has no step {step!r}")
        return steps[step]
    if kind == "load":
        return set(coverage.asset(f"load:{ref}").ops)
    if kind == "call":
        service, _, op_id = ref.partition(".")
        return {openapi.find(service, op_id).key}
    if kind == "k6_modern":
        return set(coverage.asset(f"k6:{ref}").ops)
    if kind == "k6_legacy":
        script = legacy.scripts().get(ref)
        if script is None:
            raise KeyError(f"legacy k6 script {ref!r} is not in catalog/legacy-k6.yaml")
        return set(script.ops)
    if kind == "playwright":
        specs = inventory.entries("playwright")
        if ref not in specs:
            raise KeyError(f"Playwright spec {ref!r} is not in catalog/suite-routes.yaml")
        return set(specs[ref].get("ops") or ())
    if kind == "tool":
        from .tools import registry

        if ref not in registry.tools():
            raise KeyError(f"no tool {ref!r} in rtpe_qa.tools")
        return set(registry.tools()[ref].operations)
    raise KeyError(f"unknown executor kind {kind!r} (known: {', '.join(EXECUTOR_KINDS)})")


def executor_assets(comp: Component) -> list[str]:
    """Executor ids of the matrix (rtpe_qa.coverage.assets) that implement the component."""
    ids = []
    for kind, refs in comp.executor.items():
        for ref in refs:
            if kind == "agent":
                ids.append(ref)
            elif kind == "recipe":
                ids.append(f"recipe:{ref.partition('#')[0]}")
            elif kind == "load":
                ids.append(f"load:{ref}")
            elif kind == "k6_modern":
                ids.append(f"k6:{ref}")
            elif kind == "k6_legacy":
                ids.append(f"legacy:{ref}")
            elif kind == "playwright":
                ids.append(_playwright_group(ref))
            elif kind == "tool":
                ids.append(f"tool:{ref}")
    return [i for i in dict.fromkeys(ids) if i]


def _playwright_group(spec: str) -> str:
    import fnmatch

    for group, pattern in catalog.load("executors")["playwright_runner"]["groups"].items():
        if fnmatch.fnmatch(spec, pattern):
            return f"pw:{group}"
    return ""


def validate() -> list[str]:
    """Problems in components/*.yaml (empty list = valid)."""
    problems: list[str] = []
    comps = load_all()
    datasets = set((catalog.load("datasets").get("datasets") or {}))
    known_ops = {o.key for o in openapi.load_operations()}
    for name, comp in comps.items():
        where = f"components/{comp.file}"
        missing = [k for k in REQUIRED if k not in comp.raw]
        if missing:
            problems.append(f"{where}: missing field(s) {', '.join(missing)}")
            continue
        if comp.file != f"{name}.yaml":
            problems.append(f"{where}: file name must be {name}.yaml")
        if comp.service not in SERVICES:
            problems.append(f"{where}: unknown service {comp.service!r}")
        for field_ in ("inputs", "outputs", "requires", "produces"):
            if not isinstance(comp.raw[field_], list):
                problems.append(f"{where}: {field_} must be a list")
        bad_ops = [op for op in comp.operations if op not in known_ops]
        if not comp.operations or bad_ops:
            problems.append(f"{where}: operations must be non-empty keys of specs/ (unknown: {', '.join(bad_ops) or '-'})")
            continue
        if comp.service != "all" and not any(op.startswith(f"{comp.service}.") for op in comp.operations):
            problems.append(f"{where}: no operation of its own service {comp.service}")
        for req in comp.requires:
            if req not in comps and req not in datasets:
                problems.append(f"{where}: requires {req!r}, which is neither a component nor a cataloged dataset")
        kinds = {_kind(op) for op in comp.operations}
        if "delete" in kinds and not comp.destructive:
            problems.append(f"{where}: sends a DELETE but destructive is false")
        if comp.prod_safe and kinds != {"read"}:
            problems.append(f"{where}: prod_safe needs read-only operations")
        if comp.writes and not comp.destructive and not comp.cleanup:
            problems.append(f"{where}: writes data, so it needs a cleanup component")
        if comp.cleanup and comp.cleanup not in comps:
            problems.append(f"{where}: cleanup {comp.cleanup!r} is not a component")
        if comp.cleanup and comp.cleanup in comps and not comps[comp.cleanup].destructive:
            problems.append(f"{where}: cleanup {comp.cleanup!r} is not destructive (it must delete)")
        if not comp.executor and not comp.blocked:
            problems.append(f"{where}: executor is empty (or say why the agent never runs it: blocked)")
        for kind, refs in comp.executor.items():
            for ref in refs:
                try:
                    sent = executor_operations(kind, ref)
                except (KeyError, ImportError, ValueError) as exc:
                    problems.append(f"{where}: executor {kind}: {ref} does not resolve ({exc.args[0] if exc.args else exc})")
                    continue
                if sent is not None and not sent & set(comp.operations):
                    problems.append(f"{where}: executor {kind}: {ref} sends none of the component's operations")
                why = executor_blocked(kind, ref)
                if why:
                    problems.append(f"{where}: executor {kind}: {ref} cannot run ({why}); list only runnable executors")
    return problems


def executor_blocked(kind: str, ref: str) -> str | None:
    """Why an executor reference can never run (None when it can): `call` only reads; blocked legacy scripts and k6
    scenarios; Playwright specs excluded from every group (user decision 2026-11-27); recipes blocked by a finding."""
    from . import executors, legacy

    if kind == "recipe":
        from .recipe import load_recipe

        data = load_recipe(ref.partition("#")[0])
        return None if data.get("unblocked_for") else data.get("blocked")
    if kind == "call":
        service, _, op_id = ref.partition(".")
        return None if openapi.classify(openapi.find(service, op_id)) == "read" else "`rtpe-qa call` only reads"
    if kind == "k6_legacy":
        script = legacy.scripts().get(ref)
        return script.blocked if script else None
    if kind == "k6_modern":
        return (catalog.load("executors")["k6_modern_runner"]["scenarios"].get(ref) or {}).get("blocked")
    if kind == "playwright":
        return executors.playwright_excluded().get(ref)
    return None


def format_list() -> str:
    lines = []
    for name, comp in load_all().items():
        flags = ("destructive " if comp.destructive else "") + ("prod-safe" if comp.prod_safe else "")
        runs = f"BLOCKED: {comp.blocked}" if comp.blocked else f"executors: {', '.join(executor_assets(comp)) or 'call only'}"
        lines.append(f"{name:<28} {comp.service:<11} {len(comp.operations):>2} ops  {flags:<22} {runs}")
    return "\n".join(lines)
