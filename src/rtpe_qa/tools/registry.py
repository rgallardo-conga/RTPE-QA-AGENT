"""The tool registry: every tool of rtpe_qa.tools, validated against the specs, the component manifests and itself."""

from __future__ import annotations

from functools import lru_cache

from .. import openapi
from .core import SERVICES, SIDE_EFFECTS, ToolError, ToolSpec

MODULES = ("dimension", "dimension_meta", "lookup", "evaluation", "conversion", "units", "uom", "prontoui", "cross")


@lru_cache(maxsize=None)
def tools() -> dict[str, ToolSpec]:
    import importlib

    out: dict[str, ToolSpec] = {}
    for module in MODULES:
        for spec in importlib.import_module(f"rtpe_qa.tools.{module}").TOOLS:
            if spec.name in out:
                raise ValueError(f"duplicate tool {spec.name}")
            out[spec.name] = spec
    return dict(sorted(out.items()))


def get(name: str) -> ToolSpec:
    found = tools().get(name)
    if found is None:
        close = [n for n in tools() if name.lower() in n or n in name.lower()][:6]
        raise ToolError(f"No tool {name!r}." + (f" Similar: {', '.join(close)}." if close else " See `rtpe-qa tools list`."))
    return found


def by_service(service: str | None = None) -> list[ToolSpec]:
    return [t for t in tools().values() if service in (None, t.service)]


def validate() -> list[str]:
    """Problems in the registry (empty = valid)."""
    from .. import manifests

    problems = []
    known_ops = {o.key for o in openapi.load_operations()}
    comps = manifests.load_all()
    all_tools = tools()
    kinds_produced = {k for t in all_tools.values() for k in t.produces}
    for name, t in all_tools.items():
        where = f"tool {name}"
        if t.side_effect not in SIDE_EFFECTS:
            problems.append(f"{where}: unknown side effect {t.side_effect!r}")
        if t.service not in SERVICES:
            problems.append(f"{where}: unknown service {t.service!r}")
        bad = [op for op in t.operations if op not in known_ops]
        if bad:
            problems.append(f"{where}: operations not in specs/: {', '.join(bad)}")
        kinds = {openapi.classify(openapi.find(*op.split(".", 1))) for op in t.operations if op in known_ops}
        if t.side_effect == "read" and kinds - {"read"}:
            problems.append(f"{where}: declared read but sends {', '.join(sorted(kinds - {'read'}))}")
        if t.cleanup and t.cleanup not in all_tools:
            problems.append(f"{where}: cleanup {t.cleanup!r} is not a tool")
        if t.produces and t.side_effect != "read" and not t.cleanup:
            problems.append(f"{where}: produces {', '.join(t.produces)} but has no cleanup tool")
        if t.component and t.component not in comps:
            problems.append(f"{where}: component {t.component!r} has no manifest in components/")
        for req in t.requires:
            if req not in kinds_produced and req not in ("dataset",):
                problems.append(f"{where}: requires {req!r}, which no tool produces")
        if len({p.name for p in t.params}) != len(t.params):
            problems.append(f"{where}: duplicate parameter names")
    return problems
