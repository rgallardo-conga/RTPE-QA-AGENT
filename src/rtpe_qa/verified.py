"""Verified live: the result of every operation an executor sent in a live run, recorded from the run reports.

runs/ is git-ignored, so `rtpe-qa verified --record` keeps the durable record in catalog/verified-live.yaml (generated,
committed). The matrix shows it next to the planned coverage: planned = an executor would send the operation for that
test type; verified live = that executor sent it in a live run, and the latest such run passed (or met a known,
documented issue). Per operation and executor the latest live run wins.

Verdicts: pass, known (an open issue in catalog/verified-behavior.yaml), warn (works, but differs from the spec or was
rejected before auth), fail.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

import yaml

from . import catalog, openapi

RECORD = "verified-live"
ORDER = {"pass": 0, "known": 1, "warn": 2, "fail": 3}
GOOD = ("pass", "known")
_SWEEP = {"pass": "pass", "known": "known", "contract": "warn", "drift": "fail", "client": "fail", "server": "fail", "error": "fail"}
_HEADER = ("# Live results per operation and executor, recorded from the live run reports (runs/<testid>/*.json) by\n"
           "# `rtpe-qa verified --record`. Generated: do not edit by hand. Per operation and executor the latest live run\n"
           "# wins (`operations`), and per serving cluster too (`clusters`: a run on one cluster never replaces another\n"
           "# cluster's result). Verdicts: pass, known (open issue in verified-behavior.yaml), warn, fail. docs/test-matrix.md\n"
           "# shows it.\n"
           "# Runs: served_by = the cluster/namespace that served the run's entrance for its tenant (catalog/serving.yaml, rtpe-qa\n"
           "# route-check; the routing can differ per tenant). serving_basis: measured (server-side comparison) = rtpe-qa compare\n"
           "# --run found the run's requests on that cluster; measured (route-check <run>) = a route-check of the run's tenant\n"
           "# through the run's entrance, from where it ran (the latest made before the run, else the first made after it);\n"
           "# nominal = the realm's own cluster: no route-check of that tenant and entrance. serving_unmeasured: the services\n"
           "# that route-check sent no marker for (their cluster is not measured for the run; uom and prontoui have own hosts).\n")


def record_path() -> Path:
    return catalog.root() / "catalog" / f"{RECORD}.yaml"


def _worse(a: str | None, b: str) -> str:
    return b if a is None or ORDER[b] > ORDER[a] else a


def _concrete(service: str, method: str, url: str) -> str | None:
    path = url.split("/api", 1)[1] if "/api" in url else url
    op = openapi.match_concrete(service, method, path.split("?", 1)[0])
    return op.key if op else None


def _gap_run(recipe: str, report: dict[str, Any]) -> bool:
    """A generated lifecycle recipe run by an account its `account_gap` lists (catalog/lifecycles.yaml): the permission
    the account lacks answers, not the endpoint (e.g. 403 CONV-000403 on the unit routes for the EC accounts)."""
    if not recipe.startswith("lifecycle-"):
        return False
    entry = (catalog.load("lifecycles").get("lifecycles") or {}).get(recipe[len("lifecycle-"):]) or {}
    account = (report.get("who") or {}).get("service_account") if isinstance(report.get("who"), dict) else None
    return bool(account) and account in ((entry.get("account_gap") or {}).get("accounts") or [])


def extract(report: dict[str, Any]) -> dict[str, dict[str, str]]:
    """{operation key: {executor id: verdict}} for one live report; {} for dry runs and reports without operations."""
    if not report.get("live"):
        return {}
    kind, data = report.get("kind", ""), report.get("data") or []
    out: dict[str, dict[str, str]] = {}

    def add(key: str | None, asset: str, verdict: str | None) -> None:
        if key and verdict:
            out.setdefault(key, {})[asset] = _worse(out.get(key, {}).get(asset), verdict)

    if kind in ("sweep", "sweep-smoke"):
        for r in data:
            op = r.get("op") or {}
            add(f"{op.get('service')}.{op.get('operation_id')}", kind, _SWEEP.get(r.get("verdict")))
    elif kind == "security-operations":
        for f in data:
            add(f.get("service"), "security-operations", {"pass": "pass", "warn": "warn", "fail": "fail"}.get(f.get("verdict")))
    elif kind == "security":
        cfg = catalog.load("security")
        probe_op = {s: f"{s}.{p['op']}" for s, p in cfg["probes"].items()}
        cross_op = {o["service"]: f"{o['service']}.{o['op']}" for o in cfg["cross_tenant"]["objects"]}
        for f in data:
            ops = cross_op if f.get("check", "").startswith("S5") else probe_op
            add(ops.get(f.get("service")), "security", {"pass": "pass", "warn": "warn", "fail": "fail"}.get(f.get("verdict")))
    elif kind == "health":
        for r in data:
            if r.get("gap"):  # not sent: an account gap is no result for the endpoint
                continue
            req = r.get("request") or {}
            verdict = "pass" if r.get("ok") else ("known" if r.get("known_issue") else "fail")
            add(_concrete(req.get("service", ""), req.get("method", "GET"), req.get("url", "")), "health", verdict)
    elif kind == "eval-smoke":
        for r in data:  # mirrors components.evaluation.EvalResult.ok
            good = r.get("status") == 200 and (r.get("items") or 0) > 0 and r.get("correct") == r.get("items")
            add(_concrete("evaluation", "POST", r.get("url", "")), "eval-smoke", "pass" if good else "fail")
    elif kind.startswith("recipe-loadfix-"):
        pass  # the fixture of a read load (its own objects): the load report carries the per-endpoint results
    elif kind.startswith("recipe-"):
        asset = f"recipe:{kind[len('recipe-'):]}"
        if _gap_run(kind[len("recipe-"):], report):
            return {}  # sent by an account the lifecycle lists as an account gap: no result for its endpoints
        for r in data:
            add(r.get("call"), asset, "pass" if r.get("ok") else "fail")
    elif kind.startswith("load-") and isinstance(data, dict) and data.get("workload"):
        asset = f"load:{data['workload']}"  # recorded per test type: a run verifies only its profile's columns
        verdicts = data.get("verdicts")
        if verdicts is None:
            verdicts = _load_verdicts_before_types(data, data.get("profile") or kind[len("load-"):])
        for key, per in verdicts.items():
            for test_type, verdict in per.items():
                add(key, f"{asset}@{test_type}", verdict)
    elif kind == "approved-cleanup" and isinstance(data, dict):
        for r in data.get("requests") or []:
            if r.get("method") == "DELETE":
                good = isinstance(r.get("status"), int) and 200 <= r["status"] < 300
                add(r.get("call"), "approved-cleanup", "pass" if good else "fail")
    elif kind == "tools-session":  # rtpe_qa.tools.runner: per operation and tool, the worst answer of the session
        for r in data:
            add(r.get("op"), f"tool:{r.get('tool')}", r.get("verdict") if r.get("verdict") in ORDER else None)
    elif kind == "k6-suite" and isinstance(data, dict):  # live k6 suite runs: per operation, from k6's own JSON points
        for sc in data.get("scenarios") or []:
            for key, r in (sc.get("operations") or {}).items():
                add(key, f"k6:{sc.get('scenario')}", r.get("verdict") if r.get("verdict") in ORDER else None)
    return out


def _load_verdicts_before_types(data: dict[str, Any], profile_name: str) -> dict[str, dict[str, str]]:
    """Load reports written before verdicts per type (2026-11-30): per endpoint, the worst unexpected rate, under the
    profile's load-type types (no performance verdict: those reports did not keep it)."""
    from .load import profile_types

    types = [t for t in profile_types(profile_name) if t != "performance"]
    limit = float((catalog.load("load-reads").get("gates") or {}).get("error_rate_max", 0.01))
    worst: dict[str, float] = {}
    for s in data.get("summaries") or []:
        for key, m in (s.get("per_op") or {}).items():
            worst[key] = max(worst.get(key, 0.0), float(m.get("unexpected_rate") or 0.0))
    out: dict[str, dict[str, str]] = {}
    for row in data.get("verification") or []:
        if not row.get("ok") and row.get("key"):
            out[row["key"]] = {t: "fail" for t in types}
    for e in data.get("endpoints") or []:
        if e.get("key") in worst:
            out[e["key"]] = {t: "pass" if worst[e["key"]] <= limit else "fail" for t in types}
    return {k: v for k, v in out.items() if v}


def load(path: Path | None = None) -> dict[str, Any]:
    path = path or record_path()
    if not path.is_file():
        return {"runs": {}, "operations": {}, "clusters": {}}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {"runs": data.get("runs") or {}, "operations": data.get("operations") or {}, "clusters": data.get("clusters") or {}}


def _result_kind(kind: str) -> bool:
    """A report kind that carries results per operation (extract reads it): not leftovers, route-check or compare."""
    return (kind in ("sweep", "sweep-smoke", "security", "security-operations", "health", "eval-smoke", "approved-cleanup",
                     "tools-session", "k6-suite")
            or (kind.startswith(("recipe-", "load-")) and not kind.startswith("recipe-loadfix-")))


def live_reports(testids: Iterable[str] | None = None, silent: set[str] | None = None) -> list[dict[str, Any]]:
    """The live reports with results in runs/ (or the given run folders). `silent` collects the runs whose live reports
    exist but yield no result (e.g. a lifecycle sent by one of its account-gap accounts): their earlier entries go."""
    from .report import runs_dir

    root = runs_dir()
    folders = [root / t for t in testids] if testids else sorted(p for p in root.glob("*") if p.is_dir()) if root.is_dir() else []
    reports = []
    quiet: set[str] = set()
    for folder in folders:
        if not folder.is_dir():
            raise FileNotFoundError(f"No run folder {folder}.")
        for f in sorted(folder.glob("*.json")):
            data = json.loads(f.read_text(encoding="utf-8"))
            if not (isinstance(data, dict) and data.get("live")):
                continue  # not a report: k6 targets, summaries
            if extract(data):
                reports.append(data)
            elif data.get("testid") and _result_kind(str(data.get("kind", ""))):
                quiet.add(data["testid"])
    if silent is not None:
        silent |= quiet - {r["testid"] for r in reports}
    return reports


def _compare_evidence(testid: str) -> str | None:
    """<cluster>/<namespace> where `rtpe-qa compare --run` found the run's requests (verdict match), when exactly one
    cluster did; None otherwise (no comparison, no request metrics, or no single match)."""
    from . import routing
    from .report import runs_dir

    path = runs_dir() / testid / "compare-server.json" if testid else None
    if path is None or not path.is_file():
        return None
    try:
        entries = json.loads(path.read_text(encoding="utf-8")).get("entries") or []
    except (OSError, ValueError):
        return None
    by_prom = {c.get("prometheus"): name for name, c in routing.clusters().items()}
    found = {f"{by_prom[e['prometheus']]}/{e.get('namespace')}" for e in entries
             if str(e.get("verdict", "")).startswith("match") and e.get("prometheus") in by_prom}
    return found.pop() if len(found) == 1 else None


def _tenant_of(account: str | None) -> str | None:
    return ((catalog.load("service-accounts").get("service_accounts") or {}).get(account or "") or {}).get("tenant_id")


def _probes_served(rep: dict[str, Any]) -> dict[str, Any]:
    """{"served_by_probes": {probe kind: cluster/namespace}} of a security-operations run: where catalog/serving.yaml
    `probes` measured each kind for the run's tenant through its entrance (coordinator 2026-12-02: the probes carry no
    valid token of the tenant, so the tenant's routing does not say where they land). {} otherwise."""
    from . import routing

    if rep.get("kind") != "security-operations":
        return {}
    where, who = rep.get("where") or {}, rep.get("who") or {}
    if not where.get("realm"):
        return {}
    tenant = who.get("tenant") or _tenant_of(who.get("service_account") or where.get("account"))
    try:
        places = routing.probe_places(where["realm"], where.get("namespace") or "PODPPS", tenant=tenant,
                                      origin_=(rep.get("serving") or {}).get("origin") or "local")
    except Exception:  # noqa: BLE001 - an unknown realm
        return {}
    found = {k: f"{v['cluster']}/{v['namespace']}" for k, v in places.items()}
    covered = {k: sorted((v.get("services") or {}).keys()) for k, v in places.items()}
    return {"served_by_probes": dict(sorted(found.items())), "probe_services": dict(sorted(covered.items()))} if found else {}


def _unmeasured(realm: str, namespace: str, origin_: str, tenant: str | None, environment: str | None) -> dict[str, Any]:
    """{"serving_unmeasured": [...]}: the services whose cluster no route-check of the tenant at the entrance measured
    (it sent no marker for them: uom and prontoui have their own hosts), or {} when it measured every service."""
    from . import routing

    cfg = catalog.load("route-check")
    missing = sorted(s for s in [*cfg["counter_services"], *cfg["net_services"]]
                     if not routing.serving(realm, namespace, s, origin_=origin_, tenant=tenant, environment=environment).measured)
    return {"serving_unmeasured": missing} if missing else {}


def _serving(rep: dict[str, Any], old: dict[str, Any] | None) -> dict[str, Any]:
    """Which cluster served the run, best evidence first:
    1. its server-side comparison (`rtpe-qa compare --run`) found its requests on one cluster (kept when the run's folder,
       which holds the comparison, is gone);
    2. a route-check of its tenant through its entrance, from where it ran (catalog/serving.yaml): the latest made before
       the run, else the first made after it. Coordinator decision 2026-12-02: a run is measured wherever a route-check of
       its tenant and entrance exists (verified-behavior serving-cluster-depends-on-tenant: the routing follows the tenant);
    3. a measured value recorded before for its tenant (a route-check no longer in catalog/serving.yaml), or the report's
       own measured `serving` for its tenant;
    4. nominal: the realm's own cluster."""
    from . import routing

    where, who = rep.get("where") or {}, rep.get("who") or {}
    account = who.get("service_account") or where.get("account")
    tenant = who.get("tenant") or where.get("tenant_id") or _tenant_of(account) or routing.default_tenant()
    environment = who.get("environment") or where.get("environment_id") or routing.environment_of(account)
    s = rep.get("serving") or {}
    origin_ = s.get("origin") or "local"
    found = _compare_evidence(rep.get("testid", ""))
    if found:
        return {"served_by": found, "origin": origin_, "serving_basis": "measured (server-side comparison)"}
    if old and old.get("serving_basis") == "measured (server-side comparison)" and old.get("served_by"):
        return {k: old[k] for k in ("served_by", "origin", "serving_basis") if old.get(k)}
    if not where.get("realm"):
        return {}
    namespace = where.get("namespace") or "PODPPS"
    try:
        m = routing.measured_at(where["realm"], namespace, tenant, str(rep.get("when_utc") or ""), origin_=origin_,
                                environment=environment)
    except Exception:  # noqa: BLE001 - an unknown realm: no serving cluster
        return {}
    if m:
        return {"served_by": f"{m['cluster']}/{m['namespace']}", "origin": origin_,
                "serving_basis": f"measured (route-check {m['run']})",
                **_unmeasured(where["realm"], namespace, origin_, tenant, environment)}
    if old and old.get("served_by") and str(old.get("serving_basis") or "").startswith("measured"):
        made = re.search(r"\((?:route-check )?(QA[0-9A-Z]+)\)", str(old.get("serving_basis")))
        if made and routing.measurement_tenant(made.group(1)) in (None, tenant):
            return {k: old[k] for k in ("served_by", "origin", "serving_basis", "serving_unmeasured") if old.get(k)}
    if s.get("cluster") and s.get("measured") and s.get("run") and (s.get("tenant") or routing.default_tenant()) == tenant:
        return {"served_by": f"{s['cluster']}/{s.get('namespace')}", "origin": origin_,
                "serving_basis": f"measured (route-check {s['run']})",
                **_unmeasured(where["realm"], namespace, origin_, tenant, environment)}
    try:
        s2 = routing.serving(where["realm"], namespace, origin_=origin_, tenant=tenant, environment=environment)
    except Exception:  # noqa: BLE001
        return {}
    if not s2.cluster:
        return {}
    return {"served_by": f"{s2.cluster}/{s2.namespace}", "origin": origin_, "serving_basis": "nominal"}


def merge(record: dict[str, Any], reports: Iterable[dict[str, Any]], silent: Iterable[str] = ()) -> dict[str, Any]:
    """New record: every (operation, executor) keeps the result of its latest live run. `silent`: runs whose reports now
    yield no result; their earlier entries are dropped, not carried."""
    silent = set(silent)
    runs = dict(record.get("runs") or {})
    ops = {k: {a: v for a, v in per.items() if v.get("run") not in silent}
           for k, per in (record.get("operations") or {}).items()}
    ops = {k: per for k, per in ops.items() if per}
    seen = sorted(reports, key=lambda r: r["when_utc"])
    for rep in seen:
        where, who = rep.get("where") or {}, rep.get("who") or {}
        runs[rep["testid"]] = {"kind": rep["kind"], "when_utc": rep["when_utc"], "realm": where.get("realm"),
                               "account": who.get("service_account") or where.get("account"),
                               **({"namespace": where["namespace"]} if where.get("namespace") else {}),
                               **_serving(rep, runs.get(rep["testid"])),
                               **_probes_served(rep)}
        for key, per_asset in extract(rep).items():
            for asset, verdict in per_asset.items():
                old = ops.get(key, {}).get(asset)
                if old is None or (runs.get(old["run"]) or {}).get("when_utc", "") <= rep["when_utc"]:
                    ops.setdefault(key, {})[asset] = {"verdict": verdict, "run": rep["testid"]}
    for t, r in runs.items():  # recorded runs whose folder is gone (runs/ is local to one machine)
        if not any(rep["testid"] == t for rep in seen):
            runs[t] = {**{k: v for k, v in r.items() if k != "serving_unmeasured"},
                       **_serving({"testid": t, "when_utc": r.get("when_utc"),
                                        "where": {"realm": r.get("realm"), "namespace": r.get("namespace")},
                                        "who": {"service_account": r.get("account")},
                                        "serving": {"origin": r.get("origin")} if r.get("origin") else {}}, r)}
    clusters = _by_cluster(record, runs, seen, silent)
    used = {v["run"] for per in ops.values() for v in per.values()}
    used |= {v["run"] for per_ops in clusters.values() for per in per_ops.values() for v in per.values()}
    return {"runs": {t: runs[t] for t in sorted(used) if runs.get(t)},
            "operations": {k: dict(sorted(v.items())) for k, v in sorted(ops.items())},
            "clusters": clusters}


def cluster_of(run: dict[str, Any] | None) -> str:
    return str((run or {}).get("served_by") or "unknown").split("/", 1)[0]


PROBE_KINDS = {"S1 no token": "none", "S2 malformed token": "malformed", "S3 unsigned JWT": "unsigned",
               "S4 token of another service": "other-service"}


def _probe_place(run: dict[str, Any], kind: str, service: str) -> tuple[str, bool]:
    """(cluster, measured) where a probe kind of a security-operations run reached `service`: the place measured for that
    kind and service (served_by_probes, probe_services), else the run's own serving cluster, unmeasured."""
    place = (run.get("served_by_probes") or {}).get(kind)
    if place and service in ((run.get("probe_services") or {}).get(kind) or []):
        return str(place).split("/", 1)[0], True
    return cluster_of(run), False


def _probe_clusters(rep: dict[str, Any], run: dict[str, Any]) -> dict[str, dict[str, str]]:
    """A security-operations run, per cluster its probes reached: {cluster: {operation: worst verdict}}. Each probe kind
    lands where catalog/serving.yaml `probes` measured it for the run's tenant and the operation's service; a kind not
    measured there counts on the run's own serving cluster."""
    out: dict[str, dict[str, str]] = {}
    for f in rep.get("data") or []:
        verdict = {"pass": "pass", "warn": "warn", "fail": "fail"}.get(f.get("verdict"))
        if not verdict or not f.get("service"):
            continue
        cluster, _ = _probe_place(run, PROBE_KINDS.get(f.get("check", ""), ""), str(f["service"]).split(".", 1)[0])
        per = out.setdefault(cluster, {})
        per[f["service"]] = _worse(per.get(f["service"]), verdict)
    return out


def _by_cluster(record: dict[str, Any], runs: dict[str, Any], seen: list[dict[str, Any]],
                silent: set[str] = frozenset()) -> dict[str, Any]:
    """{cluster: {operation: {executor: {verdict, run}}}}: the latest live result per operation and executor on each
    serving cluster (served_by of the run), so a run on one cluster never replaces another cluster's result. Rebuilt from
    the reports every time; an entry of a run whose folder is gone is carried over to that run's current cluster. A
    security-operations run counts on every cluster its probe kinds reached (served_by_probes)."""
    have = {rep["testid"] for rep in seen}
    out: dict[str, dict[str, dict[str, Any]]] = {}

    def put(run_id: str, key: str, asset: str, verdict: str, cluster: str | None = None) -> None:
        per = out.setdefault(cluster or cluster_of(runs.get(run_id)), {}).setdefault(key, {})
        old = per.get(asset)
        if old is None or (runs.get(old["run"]) or {}).get("when_utc", "") <= (runs.get(run_id) or {}).get("when_utc", ""):
            per[asset] = {"verdict": verdict, "run": run_id}

    carried = [(c, key, asset, v) for c, per_ops in (record.get("clusters") or {}).items() for key, per in per_ops.items()
               for asset, v in per.items()]
    carried += [(None, key, asset, v) for key, per in (record.get("operations") or {}).items() for asset, v in per.items()]
    for c, key, asset, v in carried:
        if v.get("run") not in have and v.get("run") not in silent and v.get("run") in runs:
            put(v["run"], key, asset, v["verdict"], c if asset == "security-operations" else None)
    for rep in seen:
        if rep.get("kind") == "security-operations" and (runs.get(rep["testid"]) or {}).get("served_by_probes"):
            for cluster, per in _probe_clusters(rep, runs[rep["testid"]]).items():
                for key, verdict in per.items():
                    put(rep["testid"], key, "security-operations", verdict, cluster)
            continue
        for key, per_asset in extract(rep).items():
            for asset, verdict in per_asset.items():
                put(rep["testid"], key, asset, verdict)
    return {c: {k: dict(sorted(v.items())) for k, v in sorted(per.items())} for c, per in sorted(out.items())}


def dump(record: dict[str, Any]) -> str:
    return _HEADER + yaml.safe_dump(record, sort_keys=False, default_flow_style=None, width=120, allow_unicode=True)


def write(testids: Iterable[str] | None = None, path: Path | None = None) -> tuple[Path, int]:
    path = path or record_path()
    silent: set[str] = set()
    reports = live_reports(testids, silent)
    record = merge(load(path), reports, silent)
    path.write_text(dump(record), encoding="utf-8", newline="\n")
    return path, len(reports)


def summary(record: dict[str, Any]) -> str:
    from collections import Counter

    lines = []
    by: dict[tuple[str, str], Counter] = {}
    for key, per in record["operations"].items():
        for asset, v in per.items():
            by.setdefault((key.split(".", 1)[0], asset), Counter())[v["verdict"]] += 1
    for (service, asset), c in sorted(by.items()):
        lines.append(f"  {service:<11}{asset:<44}" + "  ".join(f"{v} {c[v]}" for v in ORDER if c[v]))
    runs = record["runs"]
    lines.append(f"\n{len(record['operations'])} operations verified live in {len(runs)} runs: "
                 + ", ".join(f"{t} ({r['kind']}, {r['realm']})" for t, r in runs.items()))
    return "\n".join(lines)
