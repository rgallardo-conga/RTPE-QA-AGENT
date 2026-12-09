"""Coverage of the OpenAPI operations by the agent's components and (optionally) by external test sources.

Static and honest about its limits: a component covers an operation when it sends a request whose method and
route match the operation's template. `--scan` greps URL path literals in k6/Playwright sources: a match means
"the source mentions that route", not that the test asserts anything.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable

from . import catalog, openapi, policy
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
        if op.method != "GET" or (op.service, op.operation_id) in skips or policy.not_served(op):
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


# ============================================================================ endpoint x test-type matrix
# Every operation of specs/ x every test type of catalog/test-types.yaml -> the existing executors that send it.
# Built only from code and catalogs: the agent's components, recipes, sweep, security probes and load workloads,
# plus the external suites through the static-analysis snapshot (catalog/suite-routes.yaml).

KIND_ORDER = ("agent", "recipe", "load", "k6", "legacy", "playwright", "tool")
KIND_LABELS = {"agent": "agent command", "recipe": "agent recipe", "load": "agent load workload", "k6": "k6 suite (modern)",
               "legacy": "k6 legacy script", "playwright": "Playwright group", "tool": "agent tool (in a session)"}


@dataclass(frozen=True)
class Asset:
    """An existing executor and the operations it sends."""

    id: str
    kind: str  # agent | recipe | load | k6 | legacy | playwright
    types: tuple[str, ...]
    ops: frozenset[str]
    suite: str | None = None
    dataset: str | None = None
    writes: bool = False
    blocked: str | None = None
    role: str | None = None
    source: str = ""
    datasets: tuple[str, ...] = ()  # recipes: the datasets it can read (first = default)
    account_gap: str | None = None  # recipes: accounts that lack a permission it needs (catalog/lifecycles.yaml)

    def reads_dataset(self, dataset: str) -> bool:
        return dataset in (self.datasets or ((self.dataset,) if self.dataset else ()))


def _gap_text(gap: dict | None) -> str | None:
    if not gap:
        return None
    return f"{', '.join(gap['accounts'])} answer {gap['answer']}; runs with {', '.join(gap['use'])}"


def type_catalog() -> dict:
    return catalog.load("test-types")


def columns() -> list[str]:
    return list(type_catalog()["columns"])


def column_of(test_type: str) -> str:
    types = type_catalog()["types"]
    if test_type not in types:
        raise KeyError(f"Unknown test type {test_type!r}. Known: {', '.join(types)}.")
    return types[test_type]["column"]


def _route_keys(routes: list[tuple[str, str, str]]) -> frozenset[str]:
    keys = set()
    for service, method, path in routes:
        op = openapi.match_concrete(service, method, path)
        if op is None:
            raise ValueError(f"{service} {method} {path} matches no operation in specs/.")
        keys.add(op.key)
    return frozenset(keys)


def _default_datasets() -> tuple[str, ...]:
    from .target import load_service_accounts

    accounts = catalog.load("service-accounts")
    default = (accounts.get("selection") or {}).get("default_in_safe_realms")
    return load_service_accounts()[default].datasets if default else ("dataset1",)


@lru_cache(maxsize=None)
def assets() -> tuple[Asset, ...]:
    import yaml

    from . import executors, inventory, legacy

    agent = type_catalog()["agent"]
    comp = component_routes()
    out: list[Asset] = []
    for name in ("health", "eval-smoke", "probe-lookup"):
        cfg = agent[name]
        out.append(Asset(name, "agent", tuple(cfg["types"]), _route_keys(comp[cfg["component"]]),
                         suite="smoke" if name == "eval-smoke" else "health", dataset="dataset1" if name == "eval-smoke" else None,
                         source=f"rtpe_qa components: {cfg['component']}"))
    out.append(Asset("sweep", "agent", tuple(agent["sweep"]["types"]), frozenset(sweep_operations(_default_datasets())),
                     suite="health", dataset="dataset1", source="rtpe_qa.sweep + catalog/sweep.yaml"))
    from . import sweep as sweep_mod

    out.append(Asset("sweep-smoke", "agent", tuple(agent["sweep-smoke"]["types"]),
                     (frozenset(sweep_operations(_default_datasets())) & sweep_mod.smoke_reads()) | sweep_mod.smoke_extra_keys(),
                     suite="health", dataset="dataset1",
                     source="rtpe_qa.sweep --smoke (smoke_reads and smoke_extra in catalog/sweep.yaml)"))
    sec = catalog.load("security")
    sec_ops = {f"{s}.{p['op']}" for s, p in sec["probes"].items()} | {f"{o['service']}.{o['op']}" for o in sec["cross_tenant"]["objects"]}
    out.append(Asset("security", "agent", tuple(agent["security"]["types"]), frozenset(sec_ops), suite="health",
                     source="rtpe_qa.security + catalog/security.yaml"))
    from . import security

    out.append(Asset("security-operations", "agent", tuple(agent["security-operations"]["types"]),
                     frozenset(op.key for op in security.probe_operations()), suite="health", role="probe",
                     source="rtpe_qa.security (S1-S4 per operation, run-tagged)"))
    # the Pronto UI browser suite (rtpe_qa.ui): the Lookup page and the BFF calls it makes (signed-in check, menus, tables)
    out.append(Asset("ui:lookup-page", "agent", ("ui",), frozenset({"prontoui.getUser", "prontoui.getMenus",
                                                                  "prontoui.getLookups", "prontoui.getResources"}),
                     suite="health", source="rtpe_qa.ui (Edge via Python Playwright; one sign-in: rtpe-qa ui login)"))
    folder = catalog.root() / "recipes"
    from .recipe import unblocked_note

    for path in sorted(folder.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        types = tuple(data.get("types") or agent["recipe_suite"].get(data["suite"], ()))
        note = unblocked_note(data)  # blocked by a finding except where it was verified absent: runnable there
        out.append(Asset(f"recipe:{data['name']}", "recipe", types, frozenset(_calls_in(data)), suite=data["suite"],
                         dataset=data.get("dataset"), writes=bool(data.get("writes")),
                         blocked=None if note else data.get("blocked"),
                         source=f"recipes/{path.name}", datasets=tuple(data.get("datasets") or ()),
                         account_gap=_gap_text(data.get("account_gap")) or note))
    for name, wl in (catalog.load("load-profiles").get("workloads") or {}).items():
        out.append(Asset(f"load:{name}", "load", tuple(agent["load"]["types"]), frozenset(_calls_in(wl)), suite="load",
                         dataset=wl.get("dataset"), source="catalog/load-profiles.yaml + k6/rtpe-load.js"))
    from . import readload

    for name in readload.names():  # every eligible read endpoint, per service and dataset (catalog/load-reads.yaml)
        service, dataset = readload.parse(name)
        account = readload.default_account(dataset) or ""
        out.append(Asset(f"load:{name}", "load", tuple(agent["load"]["types"]), readload.static_ops(name),
                         suite=readload.suite_of(dataset), dataset=dataset,
                         writes=readload.owned_for(service, account, dataset) is not None,
                         role="read-load", source="catalog/load-reads.yaml + k6/rtpe-load.js (generated read workload)"))
    ex = catalog.load("executors")
    modern = inventory.entries("k6_modern")
    for name, sc in ex["k6_modern_runner"]["scenarios"].items():
        out.append(Asset(f"k6:{name}", "k6", tuple(sc.get("types") or ()), frozenset((modern.get(sc["file"]) or {}).get("ops") or ()),
                         suite=executors.k6_scenario_suite(name), writes=bool(sc.get("writes")), role=sc.get("role"),
                         blocked=sc.get("blocked"), source=f"RTPEPerformanceTestSuite/k6/{sc['file']}"))
    for script in legacy.scripts().values():
        out.append(Asset(f"legacy:{script.name}", "legacy", script.types, frozenset(script.ops), suite=script.suite,
                         dataset=script.dataset, writes=script.writes, blocked=script.blocked, role=script.role,
                         source=f"tools/k6/{script.name}"))
    pw = ex["playwright_runner"]
    specs = inventory.entries("playwright")
    for group in pw["groups"]:
        files = executors.playwright_files(group)
        out.append(Asset(f"pw:{group}", "playwright", tuple((pw.get("types") or {}).get(group) or ()),
                         frozenset(op for f in files for op in specs[f].get("ops", [])), suite="e2e" if pw["writes"][group] else "smoke",
                         writes=bool(pw["writes"][group]), role="cleanup" if group == "delete" else None,
                         source=f"RTPE-API-Test-Suite/{pw['groups'][group]}"))
    excluded = executors.playwright_excluded()
    if excluded:
        out.append(Asset("pw:excluded-specs", "playwright", ("e2e",), frozenset(op for f in excluded for op in specs.get(f, {}).get("ops", [])),
                         suite="e2e", writes=True, blocked="tenant-wide UoM configuration and fixed names (playwright_runner.excluded_specs)",
                         source="RTPE-API-Test-Suite/" + ", ".join(sorted(f.rsplit("/", 1)[-1] for f in excluded))))
    from .tools import registry as tool_registry

    for spec in tool_registry.tools().values():  # executable tools: composed inside a test session (rtpe_qa.tools)
        if not spec.operations:
            continue
        out.append(Asset(f"tool:{spec.name}", "tool", spec.types, frozenset(spec.operations),
                         suite="heavy" if spec.ec_only else ("smoke" if spec.side_effect == "read" else "e2e"),
                         writes=spec.side_effect != "read", source=f"rtpe_qa.tools ({spec.service})"))
    known = {o.key for o in openapi.load_operations()}
    for asset in out:
        unknown = sorted(asset.ops - known)
        if unknown:
            raise ValueError(f"{asset.id} sends operations that are not in specs/: {', '.join(unknown)}")
        bad = sorted(set(asset.types) - set(type_catalog()["types"]))
        if bad:
            raise ValueError(f"{asset.id} declares unknown test types: {', '.join(bad)}")
    return tuple(out)


def asset(asset_id: str) -> Asset:
    for a in assets():
        if a.id == asset_id:
            return a
    raise KeyError(f"Unknown executor {asset_id!r}. See `rtpe-qa matrix --executors`.")


def _asset_rank(a: Asset) -> tuple:
    return (a.blocked is not None, KIND_ORDER.index(a.kind), a.id)


def _good_for_column(good: set[str], column: str, type_cols: dict[str, str]) -> set[str]:
    """Executors whose latest live verdict is good for this column. A load run's verdict carries its test type
    (`load:<workload>@<type>`, rtpe_qa.verified): it counts only in that type's column (a short load run verifies load and
    performance, never soak/spike/stress)."""
    out = set()
    for g in good:
        asset_id, sep, test_type = g.partition("@")
        if not sep or not asset_id.startswith("load:"):
            out.add(g)
        elif type_cols.get(test_type) == column:
            out.add(asset_id)
    return out


def build_matrix(service: str | None = None) -> dict:
    from . import inventory, manifests, verified

    cols = columns()
    type_cols = {t: v["column"] for t, v in type_catalog()["types"].items()}
    ops = [o for o in openapi.load_operations() if service in (None, o.service)]
    all_assets = sorted(assets(), key=_asset_rank)
    blocked = {a.id for a in all_assets if a.blocked}
    excluded = policy.excluded()
    record = verified.load()
    live = {k: {a: v["verdict"] for a, v in per.items()} for k, per in record["operations"].items()}
    run_measured = _measured_for(record["runs"])
    cells: dict[str, dict[str, list[str]]] = {o.key: {c: [] for c in cols} for o in ops}
    for a in all_assets:
        a_cols = sorted({type_cols[t] for t in a.types}, key=cols.index)
        for key in a.ops & cells.keys():
            for c in a_cols:
                cells[key][c].append(a.id)
    by_op = manifests.components_by_operation()
    operations: dict[str, dict] = {}
    for o in ops:
        why = excluded.get(o.key)
        operations[o.key] = {
            "service": o.service, "operation_id": o.operation_id, "method": o.method, "path": o.path,
            "kind": openapi.classify(o), "forbidden": bool(openapi.is_forbidden(o)), "disruptive": openapi.is_disruptive(o),
            "excluded": {"category": why[0], "reason": why[1]} if why else None,
            "deprecated": o.deprecated, "components": by_op.get(o.key, []),
            "cells": {c: ids for c, ids in cells[o.key].items() if ids},
            "live": dict(sorted(live.get(o.key, {}).items())),
        }
    summary: dict[str, dict] = {}
    for o in ops:
        row = summary.setdefault(o.service, {"total": 0, "excluded": 0, "eligible": 0, "any": 0, "any_blocked_only": 0,
                                             "verified_any": 0, "serving": {},
                                             "columns": {c: {"covered": 0, "blocked_only": 0, "verified": 0} for c in cols}})
        row["total"] += 1
        if o.key in excluded:  # excluded by rule: shown apart, never counted as covered or as a gap
            row["excluded"] += 1
            continue
        row["eligible"] += 1
        runnable_any = blocked_any = verified_any = False
        good = {a for a, v in live.get(o.key, {}).items() if v in verified.GOOD}
        for c in cols:
            ids = cells[o.key][c]
            if any(i not in blocked for i in ids):
                row["columns"][c]["covered"] += 1
                runnable_any = True
            elif ids:
                row["columns"][c]["blocked_only"] += 1
                blocked_any = True
            if _good_for_column(good, c, type_cols) & set(ids):
                row["columns"][c]["verified"] += 1
                verified_any = True
        row["any"] += runnable_any
        row["any_blocked_only"] += (blocked_any and not runnable_any)
        row["verified_any"] += verified_any
        # per serving cluster: the latest result there of each executor (catalog/verified-live.yaml `clusters`)
        for cluster, per_ops in (record.get("clusters") or {}).items():
            entries = per_ops.get(o.key) or {}
            g = {a for a, v in entries.items() if v["verdict"] in verified.GOOD}
            if not g:
                continue
            hit_any = measured_any = False
            for c in cols:
                hit = _good_for_column(g, c, type_cols) & set(cells[o.key][c])
                if not hit:
                    continue
                m = any(run_measured(v["run"], o.service, cluster) for a, v in entries.items()
                        if a in g and a.partition("@")[0] in hit)
                cc = row.setdefault("serving_columns", {}).setdefault(cluster, {}).setdefault(c, {"verified": 0, "measured": 0})
                cc["verified"] += 1
                cc["measured"] += m
                hit_any, measured_any = True, measured_any or m
            if hit_any:
                sc = row["serving"].setdefault(cluster, {"verified": 0, "measured": 0})
                sc["verified"] += 1
                sc["measured"] += measured_any
    unmatched = sorted({f"{suite}:{name}: {route}" for suite in ("k6_legacy", "k6_modern", "playwright")
                        for name, facts in inventory.entries(suite).items() for route in facts.get("unmatched", [])})
    data = {
        "columns": cols,
        "assets": {a.id: {"kind": a.kind, "types": list(a.types), "operations": len(a.ops), "writes": a.writes, "suite": a.suite,
                          "dataset": a.dataset, "datasets": list(a.datasets), "blocked": a.blocked, "role": a.role,
                          "account_gap": a.account_gap, "source": a.source} for a in all_assets},
        "summary": dict(sorted(summary.items())),
        "operations": operations,
        "live_runs": record["runs"],
        "unmatched_routes": unmatched,
    }
    data["gaps"] = _gaps(data)
    return data


def _pct(n: int, total: int) -> str:
    return f"{round(100 * n / total)}%" if total else "-"


def _gaps(m: dict) -> list[str]:
    cols, summary = m["columns"], m["summary"]
    ops = {k: o for k, o in m["operations"].items() if not o["excluded"]}
    total = sum(r["eligible"] for r in summary.values())
    gaps = []
    per_col = {c: sum(r["columns"][c]["covered"] for r in summary.values()) for c in cols}
    for c in cols:
        if per_col[c] == 0:
            hint = " (no browser test suite for the Pronto UI exists yet)" if c == "ui" else ""
            gaps.append(f"{c}: no executor covers any operation{hint}.")
    for c in ("security", "contract", "soak/spike/stress", "performance"):
        if c in per_col and 0 < per_col[c] < total * 0.1:
            gaps.append(f"{c}: only {per_col[c]} of {total} eligible operations ({_pct(per_col[c], total)}).")
    for service, row in summary.items():
        empty = [c for c in cols if c != "ui" and row["columns"][c]["covered"] == 0]
        if empty:
            gaps.append(f"{service}: nothing runnable for {', '.join(empty)}.")
    for service, row in summary.items():
        none = [o for o in ops.values() if o["service"] == service and not o["cells"]]
        if none:
            kinds = {k: sum(1 for o in none if o["kind"] == k) for k in ("read", "write", "delete")}
            gaps.append(f"{service}: {len(none)} of {row['eligible']} eligible operations have no executor at all "
                        f"({kinds['read']} read, {kinds['write']} write, {kinds['delete']} delete).")
    writes_no_e2e = [o for o in ops.values() if o["kind"] != "read" and "e2e" not in o["cells"]]
    if writes_no_e2e:
        by_service: dict[str, int] = defaultdict(int)
        for o in writes_no_e2e:
            by_service[o["service"]] += 1
        gaps.append("eligible write/delete operations without e2e coverage: "
                    + ", ".join(f"{s} {n}" for s, n in sorted(by_service.items())) + ".")
    blocked_ids = {i for i, a in m["assets"].items() if a["blocked"]}
    load_cols = [c for c in ("load", "soak/spike/stress", "performance") if c in cols]
    runnable = lambda o, c: any(i not in blocked_ids for i in o["cells"].get(c, []))  # noqa: E731
    reads = [o for o in ops.values() if not o["excluded"] and o["kind"] == "read"]
    reads_unloaded = [o for o in reads if not all(runnable(o, c) for c in load_cols)]
    if load_cols:
        gaps.append(f"eligible read operations without {', '.join(load_cols)} coverage: {len(reads_unloaded)} of {len(reads)}"
                    + (": " + ", ".join(sorted(o["operation_id"] for o in reads_unloaded)[:12]) if reads_unloaded else "") + ".")
        writes = [o for o in ops.values() if not o["excluded"] and o["kind"] != "read"]
        gaps.append(f"write/delete operations under load: by design only the k6 suites with mass writes on an EC account "
                    f"(rule 7): {sum(1 for o in writes if runnable(o, 'load'))} of {len(writes)} eligible.")
    blocked_only = sorted(k for k, o in ops.items() if o["cells"] and all(i in blocked_ids for ids in o["cells"].values() for i in ids))
    if blocked_only:
        gaps.append(f"covered only by blocked legacy scripts (need a fix in tools/k6 first): {', '.join(blocked_only)}.")
    if m["unmatched_routes"]:
        gaps.append(f"{len(m['unmatched_routes'])} routes called by the suites are not in specs/ (spec drift candidates, see the end).")
    return gaps


def _cell(ids: list[str], blocked: set[str]) -> str:
    runnable = [i for i in ids if i not in blocked]
    if runnable:
        return str(len(runnable))
    return "b" if ids else ""


def matrix_markdown(m: dict) -> str:
    cols, summary, ops, assets_ = m["columns"], m["summary"], m["operations"], m["assets"]
    blocked = {i for i, a in assets_.items() if a["blocked"]}
    total = sum(r["total"] for r in summary.values())
    eligible = sum(r["eligible"] for r in summary.values())
    out = [
        "# RTPE test matrix: endpoint x test type",
        "",
        f"Generated by `rtpe-qa matrix --write` (`rtpe_qa.coverage`) from `specs/` ({total} operations), the agent's own",
        "executors (components, recipes, sweep, security probes, load workloads) and the external suites, read through",
        "the static-analysis snapshot `catalog/suite-routes.yaml` (`rtpe-qa inventory --refresh`). Do not edit by hand.",
        "",
        f"{total - eligible} operations are **excluded by rule** (`rtpe_qa.policy`): bulk or tenant-wide deletes, tenant-wide",
        "configuration writes and routes the service does not serve. The agent never sends them; they are listed apart",
        f"and are neither coverage nor gaps. The {eligible} remaining operations are **eligible**.",
        "",
        "A cell counts the eligible operations that at least one **runnable** executor sends for that test type (percent",
        "of the service's eligible operations). `+n b` = n more operations sent only by **blocked** scripts (existing",
        "coverage the agent refuses to run, see the executor list). Plan any cell with",
        "`rtpe-qa test --service <svc> [--operation <id>] --type <type> --realm qa2` (dry run by default).",
        "",
        "## Summary",
        "",
        "| service | ops | excluded | eligible | " + " | ".join(cols) + " | any type |",
        "|---|---:|---:|---:|" + "---:|" * (len(cols) + 1),
    ]
    totals = {c: [0, 0] for c in cols}
    any_total = [0, 0]
    for service, row in summary.items():
        cells = []
        for c in cols:
            v = row["columns"][c]
            totals[c][0] += v["covered"]
            totals[c][1] += v["blocked_only"]
            cells.append(_summary_cell(v["covered"], v["blocked_only"], row["eligible"]))
        any_total[0] += row["any"]
        any_total[1] += row["any_blocked_only"]
        out.append(f"| {service} | {row['total']} | {row['excluded']} | {row['eligible']} | " + " | ".join(cells)
                   + f" | {_summary_cell(row['any'], row['any_blocked_only'], row['eligible'])} |")
    out.append(f"| **total** | **{total}** | **{total - eligible}** | **{eligible}** | "
               + " | ".join(_summary_cell(*totals[c], eligible) for c in cols) + f" | {_summary_cell(*any_total, eligible)} |")
    out += _verified_section(m)
    out += _accounts_section()
    out += ["", "## Main gaps", ""] + [f"- {g}" for g in m["gaps"]]
    out += ["", "## Excluded by rule", "",
            "Never sent by the agent (not even as a security probe). Categories: **forbidden** (bulk or tenant-wide deletes,",
            "`catalog/generic-client.yaml` forbidden_operation_patterns), **tenant-wide** (configuration of the whole tenant,",
            "tenant_wide_paths, or writes that cannot be tied to run-tagged objects), **not served** (documented in the spec",
            "but not served; `catalog/verified-behavior.yaml` wins over the specs). Executors listed are external suites that",
            "send them on their own data.", "",
            "| service | forbidden | tenant-wide | not served |", "|---|---:|---:|---:|"]
    for service in summary:
        cats = [o["excluded"]["category"] for o in ops.values() if o["service"] == service and o["excluded"]]
        out.append(f"| {service} | " + " | ".join(str(cats.count(c)) for c in ("forbidden", "tenant-wide", "not served")) + " |")
    out.append("")
    for service in summary:
        excl = [o for o in ops.values() if o["service"] == service and o["excluded"]]
        if not excl:
            continue
        out.append(f"<details><summary>{service}: {len(excl)} excluded</summary>\n")
        for o in excl:
            sent_by = sorted({i for ids in o["cells"].values() for i in ids})
            extra = f" Sent by: {', '.join(f'`{i}`' for i in sent_by)}." if sent_by else ""
            out.append(f"- `{o['method']} {o['path']}` ({o['operation_id']}): **{o['excluded']['category']}**, "
                       f"{o['excluded']['reason']}.{extra}")
        out.append("\n</details>\n")
    out += ["## Executors", "", "| executor | kind | types | ops | writes | suite / dataset | status |", "|---|---|---|---:|---|---|---|"]
    for aid, a in assets_.items():
        status = f"blocked: {a['blocked']}" if a["blocked"] else ("cleanup" if a["role"] == "cleanup" else "runnable")
        if a.get("account_gap") and not a["blocked"]:
            status += f" (account gap: {a['account_gap']})"
        ds = f"{a['suite'] or '-'} / {' or '.join(a.get('datasets') or []) or a['dataset'] or '-'}"
        writes = ("fixture only" if a["role"] == "read-load" else "yes") if a["writes"] else "no"
        out.append(f"| `{aid}` | {KIND_LABELS[a['kind']]} | {', '.join(a['types']) or '-'} | {a['operations']} | "
                   f"{writes} | {ds} | {status} |")
    out += ["", "## Eligible operations with no executor", "",
            "Closest option for each: `rtpe-qa call` (one guarded request) or a recipe step from `rtpe-qa example <service> <operationId>`.",
            "`~` = disruptive (EC account).", ""]
    for service in summary:
        none = [o for o in ops.values() if o["service"] == service and not o["cells"] and not o["excluded"]]
        if not none:
            continue
        out.append(f"<details><summary>{service}: {len(none)} operations</summary>\n")
        for o in none:
            flag = "~" if o["disruptive"] else ""
            out.append(f"- {flag}`{o['method']} {o['path']}` ({o['operation_id']}, {o['kind']})")
        out.append("\n</details>\n")
    out += ["## Per-operation matrix", "",
            "Eligible operations with at least one executor. Numbers = runnable executors for that type, `b` = only blocked scripts.",
            "`live` = latest live result per executor (catalog/verified-live.yaml).", ""]
    for service in summary:
        covered = [o for o in ops.values() if o["service"] == service and o["cells"] and not o["excluded"]]
        if not covered:
            continue
        out.append(f"<details><summary>{service}: {len(covered)} operations</summary>\n")
        out.append("| operation | method and path | " + " | ".join(cols) + " | executors | live |")
        out.append("|---|---|" + "---|" * (len(cols) + 2))
        for o in covered:
            ids = sorted({i for v in o["cells"].values() for i in v}, key=lambda i: (i in blocked, list(assets_).index(i)))
            shown = ", ".join(f"`{i}`" + (" (blocked)" if i in blocked else "") for i in ids)
            row = " | ".join(_cell(o["cells"].get(c, []), blocked) for c in cols)
            live = ", ".join(f"{a}: {v}" for a, v in o["live"].items())
            out.append(f"| {o['operation_id']} | `{o['method']} {o['path']}` | {row} | {shown} | {live} |")
        out.append("\n</details>\n")
    if m["unmatched_routes"]:
        out += ["## Routes the suites call that are not in specs/", "",
                "Candidates for `catalog/verified-behavior.yaml` (spec drift) or for a fix in the scripts.", ""]
        out += [f"- {r}" for r in m["unmatched_routes"]]
    return "\n".join(out) + "\n"


def _summary_cell(covered: int, blocked_only: int, total: int) -> str:
    text = f"{covered} ({_pct(covered, total)})" if covered else "0"
    return text + (f" +{blocked_only} b" if blocked_only else "")


def _accounts_section() -> list[str]:
    """Where the executors run: the safe-realm accounts of catalog/service-accounts.yaml (generated, never edited)."""
    data = catalog.load("service-accounts")
    pool = set(data["ec_pool"]["members"])
    default = (data.get("selection") or {}).get("default_in_safe_realms")
    out = ["", "## Accounts", "",
           "Safe-realm accounts (`catalog/service-accounts.yaml`). The planner resolves one per realm, suite and dataset;",
           "`--service-account` chooses among the valid ones. Recipes with alternative datasets read the values of the",
           "chosen account's dataset; an account gap names accounts that lack a permission a recipe needs.", "",
           "| account | tenant | tenant id | environment id | realms | used for | datasets | account gaps |",
           "|---|---|---|---|---|---|---|---|"]
    for name, raw in data["service_accounts"].items():
        envs = raw.get("environment_id") or "-"
        if raw.get("by_realm"):
            envs = "; ".join(f"{r}: {(v or {}).get('environment_id') or 'TODO'}" for r, v in raw["by_realm"].items())
        gaps = "; ".join(f"{r}: {', '.join(sorted(v['denied_services']))} (no token is requested)"
                         for r, v in (raw.get("by_realm") or {}).items() if (v or {}).get("denied_services"))
        if name in pool:
            use = "heavy, destructive or disruptive suites (EC pool, one per concurrent run)"
        else:
            use = ", ".join(raw.get("purpose") or []) + (" (default)" if name == default else "")
        out.append(f"| {name} | {raw.get('tenant') or '-'} | {raw.get('tenant_id') or '-'} | {envs} | "
                   f"{', '.join(raw.get('realms') or [])} | {use} | {', '.join(raw.get('datasets') or []) or '-'} | {gaps or '-'} |")
    return out


def _verified_section(m: dict) -> list[str]:
    cols, summary, ops, runs = m["columns"], m["summary"], m["operations"], m.get("live_runs") or {}
    out = ["", "## Verified live", "",
           "The summary above is **planned** coverage: an executor would send the operation. **Verified live** counts the",
           "eligible operations such an executor sent in a live run whose latest result passed (or met a known issue of",
           "`catalog/verified-behavior.yaml`), as `verified / planned`. Recorded with `rtpe-qa verified --record` into",
           "`catalog/verified-live.yaml`."]
    if not runs:
        return out + ["", "No live run recorded yet."]
    realms = sorted({r["realm"] for r in runs.values()})
    days = sorted({r["when_utc"][:10] for r in runs.values()})
    accounts = Counter(r.get("account") or "?" for r in runs.values())
    out += ["", f"Runs: {len(runs)} ({', '.join(realms)}; {days[0]}" + (f" to {days[-1]}" if days[-1] != days[0] else "")
            + "; accounts: " + ", ".join(f"{a} {n}" for a, n in sorted(accounts.items())) + ").", "",
            "| service | eligible | " + " | ".join(cols) + " | any type |", "|---|---:|" + "---:|" * (len(cols) + 1)]
    for service, row in summary.items():
        cells = [f"{v['verified']} / {v['covered']}" if v["covered"] else "-" for v in (row["columns"][c] for c in cols)]
        out.append(f"| {service} | {row['eligible']} | " + " | ".join(cells) + f" | {row['verified_any']} / {row['any']} |")
    out += _serving_section(summary, runs)
    bad = [(k, a, v) for k, o in ops.items() if not o["excluded"] for a, v in o["live"].items() if v not in ("pass", "known")]
    if bad:
        out += ["", f"Latest live result is not a pass ({len(bad)}; details in the run reports):", ""]
        out += [f"- `{k}` {a}: **{v}**" for k, a, v in sorted(bad)]
    return out


def _measured_for(runs: dict[str, dict]) -> Callable[..., bool]:
    """(run, service, cluster) -> whether the cluster that served that service in the run was measured: the run's own
    server-side comparison, or a route-check of its tenant through its entrance that sent that service (`serving_unmeasured`
    in catalog/verified-live.yaml lists the services its route-check did not send: the RTPE-EC route-checks of 2026-12-02
    sent no uom or prontoui marker). A security-operations run: the clusters its probe kinds were measured to reach
    (served_by_probes)."""

    def measured(run: str, service: str, cluster: str | None = None) -> bool:
        r = runs.get(run) or {}
        probes = r.get("served_by_probes")
        if probes and cluster is not None:  # a probe kind measured for this service on this cluster
            covered = r.get("probe_services") or {}
            return any(str(p).split("/", 1)[0] == cluster and service in (covered.get(k) or []) for k, p in probes.items())
        return str(r.get("serving_basis") or "").startswith("measured") and service not in (r.get("serving_unmeasured") or [])

    return measured


def _serving_section(summary: dict, runs: dict) -> list[str]:
    """Verified live per serving cluster, and where each entrance lands per origin (catalog/serving.yaml)."""
    from . import catalog as cat, routing

    names = list(routing.clusters())
    names += sorted({c for row in summary.values() for c in row.get("serving", {})} - set(names))
    out = ["", "### Verified live per serving cluster", "",
           "The cluster that served the runs behind each verified operation (`served_by` of the run in",
           "`catalog/verified-live.yaml`, from `catalog/serving.yaml`, written by `rtpe-qa route-check`). An operation verified",
           "through several clusters counts in each. In brackets: how many of them come from a run whose serving cluster was",
           "measured for the operation's service: its own server-side comparison, or a route-check of its tenant through its",
           "entrance that sent that service (the latest before the run, else the first after it); the rest are nominal (the",
           "realm's own cluster: no route-check of that tenant, entrance and service).",
           "", "| service | eligible | " + " | ".join(names) + " |", "|---|---:|" + "---:|" * len(names)]
    for service, row in summary.items():
        cells = []
        for name in names:
            sc = (row.get("serving") or {}).get(name)
            cells.append(f"{sc['verified']} ({sc['measured']} measured)" if sc else "0")
        out.append(f"| {service} | {row['eligible']} | " + " | ".join(cells) + " |")
    out += _serving_type_table(summary, names)
    origins = ((cat.load("serving") or {}).get("origins") or {})
    out += ["", "Where each entrance lands (`rtpe-qa route-check`; a realm's hosts for one namespace), per tenant measured: the",
            "routing can differ per tenant (verified-behavior `serving-cluster-depends-on-tenant`); another tenant uses the",
            "realm's own cluster until it is measured.", ""]
    for o, what in routing.ORIGINS.items():
        entrances = (origins.get(o) or {}).get("entrances") or {}
        if not entrances:
            out.append(f"- From {what}: not measured yet.")
            continue
        out.append(f"- From {what}: " + "; ".join(
            f"{k} -> {e.get('cluster')} {e.get('namespace')} for {routing.tenant_label(t)} "
            f"({str(e.get('verified_utc') or '')[:10]}, {e.get('run')}"
            + (", environments of " + ", ".join(sorted(str(v.get("account")) for v in (e.get("environments") or {}).values()))
               if len(e.get("environments") or {}) > 1 else "") + ")"
            for k, holder in entrances.items() for t, e in routing.tenants_of(holder).items()) + ".")
    return out


def _serving_type_table(summary: dict, names: list[str]) -> list[str]:
    """Verified (measured) per serving cluster and test type, all services together and per service (coordinator
    2026-12-02: the user sees each cluster's coverage by type)."""
    cols = columns()
    used = [c for c in cols if any(((row.get("serving_columns") or {}).get(n) or {}).get(c)
                                   for row in summary.values() for n in names)]
    if not used:
        return []
    out = ["", "Verified live per serving cluster and test type: `verified (measured)` eligible operations, all services and",
           "per service. Each cell counts the operations whose latest result on that cluster passed (or is known) with an",
           "executor of that type.", "", "| cluster | service | " + " | ".join(used) + " |", "|---|---|" + "---:|" * len(used)]
    for name in names:
        rows = [(s, (row.get("serving_columns") or {}).get(name) or {}) for s, row in summary.items()]
        if not any(r for _, r in rows):
            continue
        total = {c: (sum(r.get(c, {}).get("verified", 0) for _, r in rows), sum(r.get(c, {}).get("measured", 0) for _, r in rows))
                 for c in used}
        out.append(f"| **{name}** | **all** | " + " | ".join(f"**{v} ({m})**" if v else "0" for v, m in total.values()) + " |")
        for service, r in rows:
            out.append(f"| {name} | {service} | " + " | ".join(
                f"{r[c]['verified']} ({r[c]['measured']})" if r.get(c) else "0" for c in used) + " |")
    return out


def matrix_json(m: dict) -> str:
    import json

    return json.dumps(m, indent=1, sort_keys=False) + "\n"


def write_matrix(folder: Path | None = None) -> tuple[Path, Path]:
    folder = folder or catalog.root() / "docs"
    m = build_matrix()
    md, js = folder / "test-matrix.md", folder / "test-matrix.json"
    md.write_text(matrix_markdown(m), encoding="utf-8", newline="\n")
    js.write_text(matrix_json(m), encoding="utf-8", newline="\n")
    return md, js


def format_matrix_summary(m: dict) -> str:
    cols, summary = m["columns"], m["summary"]
    width = max(len(c) for c in cols)
    lines = [f"{'service':<11}{'ops':>5}{'excl':>6}{'elig':>6}  " + " ".join(f"{c[:width]:>{max(6, len(c))}}" for c in cols)]
    for service, row in summary.items():
        lines.append(f"{service:<11}{row['total']:>5}{row['excluded']:>6}{row['eligible']:>6}  " + " ".join(
            f"{row['columns'][c]['covered']:>{max(6, len(c))}}" for c in cols))
    lines.append("\nEligible operations with at least one runnable executor per test type (excluded by rule: never sent). "
                 "docs/test-matrix.md has percentages, gaps, the exclusions and the per-operation detail.")
    verified_ops = sum(r["verified_any"] for r in summary.values())
    lines.append(f"Verified live (latest live run passed or known): {verified_ops} of "
                 f"{sum(r['eligible'] for r in summary.values())} eligible operations (rtpe-qa verified).")
    return "\n".join(lines)
