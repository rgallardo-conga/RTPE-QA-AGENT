"""MCP wrappers of the CLI scenario commands: sweep, security, load, compare, route-check, quiet-check, leftovers, verified.

Each wrapper runs the real `rtpe-qa <command>` in a child process, so it passes through exactly the guards of the CLI:
dry run by default (`live` must be true to send), the approval gate (`approval`), long-run limit, busy windows of the daily
pipelines, per-realm limits and the two Prometheus only. Nothing here widens what the CLI allows:
- `run_load` takes only the profiles sanity, short and baseline, and never exposes --allow-long, --allow-above-budget or
  --prom-rw (stepped, spike, soak and breakpoint are long or high load: CLI only, on the user's explicit request);
- preview and prod are never accepted: `realm` is qa1 or qa2.
The child's stdout is returned as text; the MCP transport's stdout is never touched.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

MAX_OUTPUT = 30000
LIVE_TIMEOUT_S = 1200
DRY_TIMEOUT_S = 300
LOAD_PROFILES = ("sanity", "short", "baseline")
REALMS = ["qa1", "qa2"]
_STR = {"type": "string"}
_STRS = {"type": "array", "items": _STR}
_ACCOUNT = {
    "service_account": {"type": "string", "description": "default: the realm's default account (control-developers)"},
    "approval": {"type": "string", "description": "approval id of catalog/approvals.yaml (accounts that ask before every use)"},
}
_LIVE = {"live": {"type": "boolean", "default": False, "description": "send for real; false = dry run (nothing is sent)"}}
_REALM = {"realm": {"type": "string", "enum": REALMS}}
_NS = {"namespace": {"type": "string", "enum": ["POD", "PODPPS"]}}

# name -> cli command, description, JSON-schema properties, required, flags {argument: (cli flag, kind)}; kind: str, bool, list
COMMANDS: dict[str, dict[str, Any]] = {
    "run_sweep": {
        "cmd": "sweep",
        "description": "Contract sweep: every GET that the account's dataset (or fixture=ec_own) can parameterize. "
                       "Dry run unless live=true.",
        "props": {**_REALM, **_NS, **_ACCOUNT, **_LIVE, "service": _STRS, "operation": _STR,
                  "fixture": {**_STR, "enum": ["ec_own"]}, "pause": {"type": "number"}},
        "required": ["realm"],
        "flags": {"realm": ("--realm", "str"), "namespace": ("--namespace", "str"),
                  "service_account": ("--service-account", "str"), "approval": ("--approval", "str"),
                  "service": ("--service", "list"), "operation": ("--operation", "str"), "fixture": ("--fixture", "str"),
                  "pause": ("--pause", "str")},
    },
    "run_security": {
        "cmd": "security",
        "description": "Security checks S1-S11, or with operations=true the S1-S4 auth probes on every eligible endpoint "
                       "(run-tagged names only). Dry run unless live=true. The CLI refuses security write probes in qa1.",
        "props": {**_REALM, **_NS, **_ACCOUNT, **_LIVE, "operations": {"type": "boolean"}, "service": _STRS,
                  "operation": _STR, "match": _STR, "retry_from": _STR, "pause": {"type": "number"}},
        "required": ["realm"],
        "flags": {"realm": ("--realm", "str"), "namespace": ("--namespace", "str"),
                  "service_account": ("--service-account", "str"), "approval": ("--approval", "str"),
                  "operations": ("--operations", "bool"), "service": ("--service", "list"),
                  "operation": ("--operation", "str"), "match": ("--match", "str"), "retry_from": ("--retry-from", "str"),
                  "pause": ("--pause", "str")},
    },
    "run_load": {
        "cmd": "load",
        "description": "Read load or performance with k6 (profiles sanity, short, baseline only; 5 min or less). Dry run "
                       "unless live=true. In qa2usc it is refused inside the daily pipelines' windows: run run_quiet_check first.",
        "props": {**_REALM, **_NS, **_ACCOUNT, **_LIVE, "profile": {**_STR, "enum": list(LOAD_PROFILES)}, "service": _STR,
                  "workload": _STR, "dataset": _STR, "rate": {"type": "number"},
                  "duration": {**_STR, "description": "e.g. 4m"}, "match": _STR,
                  "max_endpoints": {"type": "integer", "minimum": 1}, "record_baseline": {"type": "boolean"}},
        "required": ["realm", "profile"],
        "flags": {"realm": ("--realm", "str"), "namespace": ("--namespace", "str"),
                  "service_account": ("--service-account", "str"), "approval": ("--approval", "str"),
                  "profile": ("--profile", "str"), "service": ("--service", "str"), "workload": ("--workload", "str"),
                  "dataset": ("--dataset", "str"), "rate": ("--rate", "str"), "duration": ("--duration", "str"),
                  "match": ("--match", "str"), "max_endpoints": ("--max-endpoints", "str"),
                  "record_baseline": ("--record-baseline", "bool")},
    },
    "run_compare": {
        "cmd": "compare",
        "description": "Server side (the Prometheus of qa1s1 or qa2usc only) against a load run's client side (run) or two "
                       "windows. Read-only.",
        "props": {**_REALM, **_NS, "run": _STRS, "service": _STR, "baseline": _STR, "current": _STR, "step": _STR,
                  "baseline_shift": _STR, "prometheus": {**_STR, "description": "key of prometheus_endpoints, e.g. staging"}},
        "required": ["realm"],
        "flags": {"realm": ("--realm", "str"), "namespace": ("--namespace", "str"), "run": ("--run", "list"),
                  "service": ("--service", "str"), "baseline": ("--baseline", "str"), "current": ("--current", "str"),
                  "step": ("--step", "str"), "baseline_shift": ("--baseline-shift", "str"),
                  "prometheus": ("--prometheus", "str")},
        "live_flag": False,
    },
    "run_route_check": {
        "cmd": "route-check",
        "description": "Which cluster serves an entrance for a tenant: a read-only marker burst (2 min or less, 5 rps or less "
                       "per service) counted in the two Prometheus; or analyze=<testid> for an earlier burst. Dry run unless "
                       "live=true. Inside the daily pipelines' windows it is refused when it could land on qa2usc.",
        "props": {**_REALM, **_NS, **_ACCOUNT, **_LIVE, "service": _STRS, "rate": {"type": "number"}, "duration": _STR,
                  "record": {"type": "boolean"}, "marker": _STR,
                  "auth": {**_STR, "enum": ["none", "malformed", "unsigned", "other-service"]}, "analyze": _STR},
        "required": [],
        "flags": {"realm": ("--realm", "str"), "namespace": ("--namespace", "str"),
                  "service_account": ("--service-account", "str"), "approval": ("--approval", "str"),
                  "service": ("--service", "list"), "rate": ("--rate", "str"), "duration": ("--duration", "str"),
                  "record": ("--record", "bool"), "marker": ("--marker", "str"), "auth": ("--auth", "str"),
                  "analyze": ("--analyze", "str")},
    },
    "run_quiet_check": {
        "cmd": "quiet-check",
        "description": "Before a live qa2usc run: busy windows of the daily pipelines, their k6 series, qa2usc request rate "
                       "and CPU. Read-only. exit_code 3 means wait.",
        "props": {"cluster": _STR, "duration": {**_STR, "description": "span of the planned run, default 5m"}},
        "required": [],
        "flags": {"cluster": ("--cluster", "str"), "duration": ("--duration", "str")},
        "live_flag": False,
    },
    "run_leftovers": {
        "cmd": "leftovers",
        "description": "Read-only check for objects carrying a run tag (never deletes); must be 0 after a run that wrote. "
                       "Dry run unless live=true.",
        "props": {**_REALM, **_NS, **_ACCOUNT, **_LIVE, "run_tag": _STR, "any_tag": {"type": "boolean"}, "service": _STRS},
        "required": ["realm"],
        "flags": {"realm": ("--realm", "str"), "namespace": ("--namespace", "str"),
                  "service_account": ("--service-account", "str"), "approval": ("--approval", "str"),
                  "run_tag": ("--run-tag", "str"), "any_tag": ("--any-tag", "bool"), "service": ("--service", "list")},
    },
    "run_verified": {
        "cmd": "verified",
        "description": "Record live run reports under runs/ into catalog/verified-live.yaml (inside the repo). No network.",
        "props": {"testids": {**_STRS, "description": "run tags to record; none = every live report under runs/"}},
        "required": [],
        "flags": {},
        "live_flag": False,
    },
}


def tool_defs() -> list[dict[str, Any]]:
    """[{name, description, inputSchema, annotations}] of the wrappers."""
    out = []
    for name, meta in COMMANDS.items():
        read_only = not meta.get("live_flag", True)
        out.append({"name": name, "description": meta["description"],
                    "inputSchema": {"type": "object", "properties": meta["props"], "required": meta["required"],
                                    "additionalProperties": False},
                    "annotations": {"read_only_hint": read_only, "destructive_hint": False}})
    return out


def build_argv(name: str, args: dict[str, Any]) -> list[str]:
    """The CLI arguments of one wrapper call. ValueError for an unknown argument or a value outside the wrapper's scope."""
    meta = COMMANDS[name]
    args = dict(args or {})
    unknown = set(args) - set(meta["props"])
    if unknown:
        raise ValueError(f"unknown argument(s) for {name}: {', '.join(sorted(unknown))}")
    for key in meta["required"]:
        if not args.get(key):
            raise ValueError(f"{key} is required")
    if "realm" in args and args["realm"] not in REALMS:
        raise ValueError(f"realm must be qa1 or qa2 (preview and prod are out of scope), got {args['realm']!r}")
    if name == "run_load" and args.get("profile") not in LOAD_PROFILES:
        raise ValueError(f"profile must be one of {', '.join(LOAD_PROFILES)} (stepped, spike, soak and breakpoint are "
                         "CLI-only, on the user's explicit request)")
    argv = [meta["cmd"]]
    for key, (flag, kind) in meta["flags"].items():
        value = args.get(key)
        if value in (None, False, "", []):
            continue
        if kind == "bool":
            argv.append(flag)
        elif kind == "list":
            for item in ([value] if isinstance(value, str) else value):
                argv += [flag, str(item)]
        else:
            argv += [flag, str(value)]
    if name == "run_verified":
        argv += ["--record", *map(str, args.get("testids") or [])]
    if args.get("live") and meta.get("live_flag", True):
        argv.append("--live")
    return argv


def run(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """(JSON result, is_error). exit_code 0 passes; any other code is returned (3 = inconclusive or wait), never hidden."""
    try:
        argv = build_argv(name, args)
    except ValueError as exc:
        return {"status": "refused", "error": str(exc)}, True
    live = "--live" in argv
    command = "rtpe-qa " + " ".join(argv)
    child_env = os.environ.copy()
    if not live:
        child_env["DRY_RUN"] = "true"  # the CLI also goes live on DRY_RUN=false: a wrapper without live=true never does
    try:
        done = subprocess.run([sys.executable, "-m", "rtpe_qa", *argv], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=LIVE_TIMEOUT_S if live else DRY_TIMEOUT_S,
                              env=child_env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"status": "fail", "command": command, "error": "timed out"}, True
    text = (done.stdout or "") + (("\n[stderr]\n" + done.stderr) if (done.stderr or "").strip() else "")
    truncated = len(text) > MAX_OUTPUT
    if truncated:
        text = text[: MAX_OUTPUT // 2] + "\n... [truncated] ...\n" + text[-MAX_OUTPUT // 2:]
    return {"command": command, "live": live, "exit_code": done.returncode, "truncated": truncated,
            "output": text}, done.returncode != 0
