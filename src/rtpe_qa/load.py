"""Load, stepped, spike, soak and breakpoint runs with k6 (k6/rtpe-load.js), driven by the agent's guards.

- Only read requests are generated (built and checked by GenericClient); write-heavy load stays with the
  existing k6 suites (rtpe-qa k6-suite) and the EC accounts.
- The peak rate is checked against catalog/capacity.yaml before running (capacity.check_rate).
- Tokens go to k6 through OS environment variables RTPE_TOKEN_<SERVICE>, never on the command line or in files.
- Soak runs are split into segments shorter than the token lifetime; each segment gets fresh tokens.
- Results: k6 --summary-export JSON, parsed into p95/p99/error rate and compared with the profile gates.
"""

from __future__ import annotations

import copy
import json
import os
import random
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from . import capacity, catalog
from .generic import GenericClient
from .target import GuardError, Target

_DUR = re.compile(r"^(\d+)(s|m|h)$")


def seconds(duration: str) -> int:
    m = _DUR.match(str(duration).strip())
    if not m:
        raise GuardError(f"Invalid duration {duration!r}: use 30s, 5m or 2h.")
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]


def fmt(sec: int) -> str:
    return f"{sec // 60}m" if sec % 60 == 0 else f"{sec}s"


def profile(name: str) -> dict[str, Any]:
    profiles = catalog.load("load-profiles")["profiles"]
    if name not in profiles:
        raise GuardError(f"Unknown profile {name!r}. Known: {', '.join(profiles)}.")
    return copy.deepcopy(profiles[name])


def build_stages(prof: dict[str, Any], *, rate: float | None, base: float | None, duration: str | None,
                 start: float, ceiling: float) -> list[dict[str, Any]]:
    if prof.get("steps"):
        steps = [float(s) for s in prof["steps"]]
    elif prof.get("stepped"):
        top = min(rate or ceiling, ceiling)
        steps = capacity.ramp(start, top)
    else:
        steps = None
    if steps is not None:
        stages = []
        for s in steps:
            stages.append({"target": round(s, 2), "duration": prof.get("ramp_between", "30s")})
            stages.append({"target": round(s, 2), "duration": prof.get("step", "5m")})
        return stages
    if rate is None and any(st["target"] in ("RATE", "BASE") for st in prof["stages"]):
        raise GuardError("This profile needs --rate.")
    out = []
    for st in prof["stages"]:
        target = st["target"]
        if target == "RATE":
            target = rate
        elif target == "BASE":
            target = base if base is not None else max(1.0, round((rate or 5) / 5, 2))
        dur = st["duration"]
        if dur == "DURATION":
            dur = duration or prof.get("default_duration", "10m")
        out.append({"target": float(target), "duration": dur})
    return out


def peak(stages: list[dict[str, Any]]) -> float:
    return max(s["target"] for s in stages)


def total_seconds(stages: list[dict[str, Any]]) -> int:
    return sum(seconds(s["duration"]) for s in stages)


def segments(stages: list[dict[str, Any]], segment_max: str | None) -> list[list[dict[str, Any]]]:
    """Split stages so that no segment is longer than segment_max (soak runs vs token lifetime)."""
    if not segment_max:
        return [stages]
    limit = seconds(segment_max)
    out: list[list[dict[str, Any]]] = [[]]
    used = 0
    for st in stages:
        remaining = seconds(st["duration"])
        while remaining > 0:
            room = limit - used
            if room == 0:
                out.append([])
                used, room = 0, limit
            take = min(room, remaining)
            out[-1].append({"target": st["target"], "duration": fmt(take)})
            used += take
            remaining -= take
    return [seg for seg in out if seg]


# ----------------------------------------------------------------------------- workload


def _batch_dataset1(size: int, rnd: random.Random) -> dict[str, Any]:
    items = []
    for _ in range(size):
        node = rnd.randint(1, 1_000_000)
        items.append({"key": [{"dimName": f"DIM{d}", "nodeName": node} for d in range(1, 6)]})
    return {"batchItems": items}


def _render(value: Any, ctx: dict[str, Any]) -> Any:
    if isinstance(value, str):
        return re.sub(r"\$\{([^}]+)\}", lambda m: str(ctx[m.group(1)]), value)
    if isinstance(value, dict):
        return {k: _render(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [_render(v, ctx) for v in value]
    return value


def build_targets(client: GenericClient, workload: str, *, variants: int = 20, seed: int = 1) -> tuple[str, list[dict[str, Any]]]:
    """(service for the capacity check, request list). Every request is planned through the guards and must be a read."""
    wl = catalog.load("load-profiles")["workloads"].get(workload)
    if wl is None:
        raise GuardError(f"Unknown workload {workload!r}. Known: {', '.join(catalog.load('load-profiles')['workloads'])}.")
    if wl.get("dataset") and wl["dataset"] not in client.target.service_account.datasets:
        raise GuardError(f"Workload {workload} needs {wl['dataset']}, which {client.target.service_account.name} does not hold.")
    rnd = random.Random(seed)
    targets: list[dict[str, Any]] = []
    for req in wl["requests"]:
        loops = req.get("for_each") or {"_": [0]}
        (var, values), = loops.items()
        for value in values:
            node_count = int(req.get("nodes", 1))
            for _ in range(max(1, node_count if "${node}" in json.dumps(req) else 1)):
                ctx = {var: value, "node": rnd.randint(1, 1_000_000)}
                service, _, op_id = req["call"].partition(".")
                body = None
                if req.get("body") == "batch_dataset1":
                    body = _batch_dataset1(int(wl.get("batch_size", 10)), rnd)
                elif "body" in req:
                    body = _render(req["body"], ctx)
                planned = client.plan(service, op_id, path=_render(req.get("path") or {}, ctx), body=body)
                if planned.kind != "read":
                    raise GuardError(f"Workload {workload}: {planned.operation.key} writes data; load runs are read-only.")
                targets.append({"service": service, "op": op_id, "method": planned.operation.method,
                                "url": planned.url, "body": body, "headers": dict(planned.headers)})
                if req.get("body") == "batch_dataset1":
                    for _ in range(variants - 1):
                        targets.append({**targets[-1], "body": _batch_dataset1(int(wl.get("batch_size", 10)), rnd)})
    service = wl.get("service", "mixed")
    return service, targets


# ----------------------------------------------------------------------------- run


@dataclass
class LoadPlan:
    profile: str
    workload: str
    service: str
    stages: list[dict[str, Any]]
    segments: list[list[dict[str, Any]]]
    limit_rps: float | None
    targets: list[dict[str, Any]]
    error_rate: float
    p99_ms: float | None
    testid: str
    services: list[str] = field(default_factory=list)

    def describe(self) -> str:
        lines = [
            f"profile          : {self.profile}",
            f"workload         : {self.workload} ({len(self.targets)} request variants, services {', '.join(self.services)})",
            f"peak rate        : {peak(self.stages)} rps (budget ceiling {self.limit_rps if self.limit_rps is not None else 'n/a'} rps)",
            f"duration         : {fmt(total_seconds(self.stages))} in {len(self.segments)} k6 run(s)",
            f"client gates     : error rate < {self.error_rate}" + (f", p99 < {self.p99_ms} ms" if self.p99_ms else ""),
            f"testid           : {self.testid}",
            "stages           : " + ", ".join(f"{s['target']}rps/{s['duration']}" for s in self.stages),
        ]
        return "\n".join(lines)


def plan_load(client: GenericClient, profile_name: str, *, workload: str | None, rate: float | None, base: float | None,
              duration: str | None, testid: str, allow_above_budget: bool = False, p99_ms: float | None = None) -> LoadPlan:
    target = client.target
    if target.tier != "safe":
        raise GuardError(f"Load is not allowed in a {target.tier} realm.")
    prof = profile(profile_name)
    if prof.get("realm") and target.alias != prof["realm"] and target.realm != prof["realm"]:
        raise GuardError(f"Profile {profile_name} is defined for realm {prof['realm']}.")
    if prof.get("namespace") and target.namespace != prof["namespace"]:
        raise GuardError(f"Profile {profile_name} is defined for namespace {prof['namespace']}.")
    workload = workload or prof.get("workload")
    if not workload:
        raise GuardError("Choose a workload with --workload.")
    service, targets = build_targets(client, workload)
    services = sorted({t["service"] for t in targets})
    limits = {s: capacity.limit_rps(target.realm, s, target.namespace) for s in services}
    limit = min(limits.values()) if limits else None
    start = 1.0
    try:
        entry = capacity.service_entry(target.realm, services[0], target.namespace)
        start = float((entry.get("budget") or {}).get("start_rps") or 1)
    except Exception:  # noqa: BLE001 - the start rate is a convenience
        pass
    stages = build_stages(prof, rate=rate, base=base, duration=duration, start=start, ceiling=limit or (rate or 1))
    top = peak(stages)
    for s in services:
        capacity.check_rate(target, s, top, allow_above_budget=allow_above_budget)
    return LoadPlan(profile_name, workload, service, stages, segments(stages, prof.get("segment_max")), limit, targets,
                    float(prof.get("error_rate", 0.01)), p99_ms, testid, services)


def k6_command(plan: LoadPlan, *, targets_file: Path, summary_file: Path, segment: list[dict[str, Any]],
               realm: str, prom_rw: str | None = None, k6: str = "k6") -> list[str]:
    script = catalog.root() / "k6" / "rtpe-load.js"
    cmd = [k6, "run", str(script), "--summary-export", str(summary_file),
           "-e", f"TARGETS_FILE={targets_file}", "-e", f"STAGES={json.dumps(segment, separators=(',', ':'))}",
           "-e", f"START_RATE={max(1, int(segment[0]['target']))}", "-e", f"ABORT_ERROR_RATE={plan.error_rate * 5}",
           "-e", f"TESTID={plan.testid}", "-e", f"REALM={realm}", "-e", f"PROFILE={plan.profile}", "-e", f"WORKLOAD={plan.workload}",
           "-e", f"MAX_VUS={max(50, int(peak(segment) * 4))}", "-e", f"PRE_VUS={max(10, int(peak(segment)))}"]
    if plan.p99_ms:
        cmd += ["-e", f"P99_MS={plan.p99_ms}"]
    if prom_rw:
        cmd += ["-o", "experimental-prometheus-rw"]
    return cmd


def run_load(plan: LoadPlan, client: GenericClient, *, run_dir: Path, env: Mapping[str, str], prom_rw: str | None = None,
             k6: str = "k6") -> list[dict[str, Any]]:
    if shutil.which(k6) is None:
        raise GuardError("k6 is not installed or not on PATH.")
    run_dir.mkdir(parents=True, exist_ok=True)
    targets_file = run_dir / "targets.json"
    targets_file.write_text(json.dumps(plan.targets), encoding="utf-8")  # no tokens inside
    summaries = []
    for i, segment in enumerate(plan.segments, 1):
        child_env = dict(os.environ)
        child_env.update({k: v for k, v in env.items() if k in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY")})
        for service in plan.services:
            child_env[f"RTPE_TOKEN_{service.upper()}"] = client.tokens.token(service)  # fresh token per segment
        if prom_rw:
            child_env["K6_PROMETHEUS_RW_SERVER_URL"] = prom_rw
            child_env["K6_PROMETHEUS_RW_TREND_STATS"] = "p(95),p(99),avg,max"
        summary = run_dir / f"summary-{i}.json"
        cmd = k6_command(plan, targets_file=targets_file, summary_file=summary, segment=segment,
                         realm=client.target.realm, prom_rw=prom_rw, k6=k6)
        proc = subprocess.run(cmd, env=child_env, cwd=str(run_dir))
        result = parse_summary(summary) if summary.exists() else {"error": "no summary"}
        result["exit_code"] = proc.returncode
        result["segment"] = i
        summaries.append(result)
        if proc.returncode not in (0, 99):  # 99 = thresholds crossed; still report
            break
        if proc.returncode == 99:
            break
    return summaries


def parse_summary(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    metrics = data.get("metrics", {})
    dur = metrics.get("http_req_duration", {})
    failed = metrics.get("http_req_failed", {})
    reqs = metrics.get("http_reqs", {})
    dropped = metrics.get("dropped_iterations", {})
    return {
        "requests": reqs.get("count"),
        "rps": reqs.get("rate"),
        "p95_ms": dur.get("p(95)"),
        "p99_ms": dur.get("p(99)"),
        "max_ms": dur.get("max"),
        "error_rate": failed.get("value", failed.get("rate")),
        "dropped_iterations": dropped.get("count", 0),
        "per_service": {k.split("_")[1]: {"p95_ms": v.get("p(95)"), "p99_ms": v.get("p(99)")}
                        for k, v in metrics.items() if k.startswith("rtpe_") and k.endswith("_duration")},
    }


def gate(plan: LoadPlan, summaries: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    problems = []
    for s in summaries:
        if "error" in s:
            problems.append(f"segment {s.get('segment')}: {s['error']}")
            continue
        if s.get("error_rate") is not None and s["error_rate"] >= plan.error_rate:
            problems.append(f"segment {s['segment']}: error rate {s['error_rate']:.4f} >= {plan.error_rate}")
        if plan.p99_ms and s.get("p99_ms") and s["p99_ms"] > plan.p99_ms:
            problems.append(f"segment {s['segment']}: p99 {s['p99_ms']:.0f} ms > {plan.p99_ms} ms")
        if s.get("dropped_iterations"):
            problems.append(f"segment {s['segment']}: {s['dropped_iterations']} dropped iterations (k6 could not keep the rate: raise MAX_VUS or the service is saturated)")
        if s.get("exit_code") == 99:
            problems.append(f"segment {s['segment']}: k6 abort threshold crossed")
    return (not problems), problems


def format_summaries(summaries: list[dict[str, Any]]) -> str:
    lines = []
    for s in summaries:
        if "error" in s:
            lines.append(f"  segment {s.get('segment')}: {s['error']} (exit {s.get('exit_code')})")
            continue
        lines.append(
            f"  segment {s['segment']}: {s['requests']} req, {s['rps']:.1f} rps, p95 {s['p95_ms']:.0f} ms, p99 {s['p99_ms']:.0f} ms, "
            f"max {s['max_ms']:.0f} ms, errors {100 * (s['error_rate'] or 0):.2f} %, dropped {s['dropped_iterations']} (exit {s['exit_code']})"
        )
    return "\n".join(lines)
