"""Coverage of the OpenAPI operations by the agent's components and (optionally) by external test sources.

Static and honest about its limits: a component covers an operation when it sends a request whose method and
route match the operation's template. `--scan` greps URL path literals in k6/Playwright sources: a match means
"the source mentions that route", not that the test asserts anything.
"""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

from . import catalog, openapi
from .components import health_check

SCAN_SUFFIXES = (".js", ".ts", ".mjs")
_PATH_LITERAL = re.compile(r"(?:[`'\"]|\})(/[A-Za-z0-9_\-./{}$\[\]]*)")
_TEMPLATE = re.compile(r"\$\{[^}]*\}")


def component_routes() -> dict[str, list[tuple[str, str, str]]]:
    """component -> [(service, METHOD, concrete path)]"""
    routes: dict[str, list[tuple[str, str, str]]] = {}
    routes["health_check"] = [
        (service, "GET", path) for service, checks in health_check.ENDPOINT_SPECS for path, _ in checks
    ]
    for name, entries in (catalog.load("coverage").get("components") or {}).items():
        if not isinstance(entries, list):
            continue
        parsed = []
        for entry in entries:
            service, method, path = entry.split(" ", 2)
            parsed.append((service, method, path))
        routes[name] = parsed
    return routes


def _calls_in(obj) -> list[str]:
    out = []
    if isinstance(obj, dict):
        if isinstance(obj.get("call"), str):
            out.append(obj["call"])
        for v in obj.values():
            out.extend(_calls_in(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_calls_in(v))
    return out


def recipe_operations() -> dict[str, set[str]]:
    """operation key -> recipes / workloads / security probes that call it."""
    import yaml

    covered: dict[str, set[str]] = defaultdict(set)
    folder = catalog.root() / "recipes"
    for path in sorted(folder.glob("*.yaml")) if folder.exists() else []:
        for call in _calls_in(yaml.safe_load(path.read_text(encoding="utf-8"))):
            covered[call].add(f"recipe:{path.stem}")
    for name, wl in (catalog.load("load-profiles").get("workloads") or {}).items():
        for call in _calls_in(wl):
            covered[call].add(f"load:{name}")
    sec = catalog.load("security")
    for service, probe in sec["probes"].items():
        covered[f"{service}.{probe['op']}"].add("security")
    for obj in sec["cross_tenant"]["objects"]:
        covered[f"{obj['service']}.{obj['op']}"].add("security")
    known = {o.key for o in openapi.load_operations()}
    unknown = sorted(set(covered) - known)
    if unknown:
        raise ValueError(f"Recipes/workloads call operations that are not in specs/: {', '.join(unknown)}")
    return covered


def sweep_operations(datasets: tuple[str, ...] = ("dataset1",)) -> set[str]:
    """GETs the read sweep can parameterize for an account holding `datasets` (static analysis)."""
    cfg = catalog.load("sweep")
    names = set((cfg.get("common") or {}).get("discover", {}))
    for ds in datasets:
        d = (cfg.get("datasets") or {}).get(ds) or {}
        names |= set(d.get("static") or {}) | set(d.get("discover") or {})
    specials = {(r.get("for_param"), op) for r in (cfg.get("common") or {}).get("discover", {}).values() for op in (r.get("for_ops") or [])}
    skips = {(s["service"], s["op"]) for s in cfg.get("skip", [])}
    out = set()
    for op in openapi.load_operations():
        if op.method != "GET" or (op.service, op.operation_id) in skips:
            continue
        needed = list(op.path_params) + [p.name for p in op.params if p.where == "query" and p.required]
        if all(n in names or (n, op.operation_id) in specials for n in needed):
            out.add(op.key)
    return out


def covered_by_components() -> dict[str, set[str]]:
    """operation key -> components, recipes, workloads and security probes that exercise it."""
    covered: dict[str, set[str]] = defaultdict(set)
    for key, sources in recipe_operations().items():
        covered[key] |= sources
    for component, routes in component_routes().items():
        for service, method, path in routes:
            op = openapi.match_concrete(service, method, path)
            if op is None:
                raise ValueError(f"Component {component} uses {service} {method} {path}, which matches no operation in specs/.")
            covered[op.key].add(component)
    return covered


def scan_sources(folder: Path) -> dict[str, set[str]]:
    """operation key -> source files (relative) that mention its route. Heuristic, any service."""
    found: dict[str, set[str]] = defaultdict(set)
    ops = openapi.load_operations()
    for file in sorted(folder.rglob("*")):
        if file.suffix not in SCAN_SUFFIXES or "node_modules" in file.parts:
            continue
        try:
            text = file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        literals = {_TEMPLATE.sub("X", m).split("?", 1)[0].rstrip("/") for m in _PATH_LITERAL.findall(text)}
        literals = {p.removeprefix("/api") if p.startswith("/api/") else p for p in literals if len(p) > 1}
        methods = _methods_in(text)
        for op in ops:
            rx = op.path_regex()
            if op.method in methods and any(rx.fullmatch(p) for p in literals):
                found[op.key].add(str(file.relative_to(folder)))
    return found


def _methods_in(text: str) -> set[str]:
    low = text.lower()
    return {m.upper() for m in ("get", "post", "put", "patch", "delete") if re.search(rf"\b{m}\b", low)}


def build_report(service: str | None = None, scan: Path | list[Path] | None = None) -> dict:
    ops = [o for o in openapi.load_operations() if service in (None, o.service)]
    comp = covered_by_components()
    swept = sweep_operations()
    folders = [scan] if isinstance(scan, Path) else (scan or [])
    ext: dict[str, set[str]] = defaultdict(set)
    for folder in folders:
        for key, files in scan_sources(folder).items():
            ext[key] |= files
    scan = ", ".join(map(str, folders)) or None
    per: dict[str, dict] = {}
    for op in ops:
        row = per.setdefault(op.service, {"total": 0, "component": 0, "sweep": 0, "scan": 0, "any": 0, "kinds": defaultdict(int), "uncovered": []})
        kind = openapi.classify(op)
        row["total"] += 1
        row["kinds"][kind] += 1
        in_comp, in_sweep, in_scan = op.key in comp, op.key in swept, op.key in ext
        row["component"] += in_comp
        row["sweep"] += in_sweep
        row["scan"] += in_scan
        if in_comp or in_scan or in_sweep:
            row["any"] += 1
        else:
            row["uncovered"].append((op.operation_id, op.method, op.path, kind))
    return {"per_service": per, "scanned": str(scan) if scan else None}


def format_report(report: dict, *, uncovered: bool = False) -> str:
    per = report["per_service"]
    scan = report["scanned"]
    header = f"{'service':<11}{'ops':>5}{'read':>6}{'write':>6}{'delete':>7}{'agent':>7}{'sweep':>7}" + (f"{'scan':>6}" if scan else "") + f"{'covered':>9}{'%':>6}"
    lines = [header]
    totals = defaultdict(int)
    for service, row in sorted(per.items()):
        k = row["kinds"]
        pct = 100 * row["any"] / row["total"] if row["total"] else 0
        lines.append(
            f"{service:<11}{row['total']:>5}{k['read']:>6}{k['write']:>6}{k['delete']:>7}{row['component']:>7}{row['sweep']:>7}"
            + (f"{row['scan']:>6}" if scan else "")
            + f"{row['any']:>9}{pct:>5.0f}%"
        )
        for key in ("total", "component", "sweep", "scan", "any"):
            totals[key] += row[key]
        for kind in ("read", "write", "delete"):
            totals[kind] += k[kind]
    pct = 100 * totals["any"] / totals["total"] if totals["total"] else 0
    lines.append(
        f"{'TOTAL':<11}{totals['total']:>5}{totals['read']:>6}{totals['write']:>6}{totals['delete']:>7}{totals['component']:>7}{totals['sweep']:>7}"
        + (f"{totals['scan']:>6}" if scan else "")
        + f"{totals['any']:>9}{pct:>5.0f}%"
    )
    lines.append("")
    lines.append("agent = Python components, recipes, load workloads and security probes; sweep = GETs the read sweep can send for dataset1;")
    lines.append("scan = route mentioned in --scan sources (heuristic).")
    lines.append("Every operation can still be called with `rtpe-qa call` (read in any target; writes only on run-tagged objects).")
    if uncovered:
        for service, row in sorted(per.items()):
            lines.append(f"\n{service}: {len(row['uncovered'])} not covered")
            for op_id, method, path, kind in row["uncovered"]:
                lines.append(f"  {kind:<6} {method:<6} {path}   ({op_id})")
    return "\n".join(lines)
