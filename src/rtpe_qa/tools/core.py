"""Tool core: parameters, specs, the execution context and results.

A tool does ONE business action (create one dimension with its levels, add n nodes, create a lookup table, load its
records, create currencies, evaluate a pricing method, delete any of them...) through the generic client, so it inherits
every guard of the agent: dry run by default, realm/tier/account resolution, the run tag on what it writes, cataloged
datasets read-only, nothing bulk. On top of that a tool runs inside a test session (rtpe_qa.tools.session): the session
ledger proves what the session created, and only those objects can be changed or deleted (user decision 2026-11-28).

Side-effect classes:
  read          only reads (GET and the allowlisted read POSTs)
  write-own     writes objects named with the session's run tag, or inside objects the session created
  tenant-wide   changes tenant configuration: only EC accounts in qa2, snapshot before and restore at the end (D2)
  forbidden     never sent

Every tool measures what it sends: per call (operation, status, latency, retries, bytes, request/error id), per tool
(result, duration, time to consistency per consumer service).
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable

import httpx

from .. import openapi
from ..generic import ApiResult, GenericClient, PlannedCall, is_create
from ..sweep import Unresolved, extract
from ..target import GuardError

if TYPE_CHECKING:
    from .session import Session

SIDE_EFFECTS = ("read", "write-own", "tenant-wide", "forbidden")
SERVICES = ("conversion", "dimension", "evaluation", "lookup", "prontoui", "uom", "all")
DRY_PREFIX = "DRYRUN"
READY_PREFIX = "ready:"
_TAG = re.compile(r"\$\{tag\}")


class _Required:
    def __repr__(self) -> str:
        return "<required>"


REQUIRED: Any = _Required()


class ToolError(Exception):
    """A tool cannot run: bad parameters, or a prerequisite the session ledger does not hold."""


class ToolFailure(Exception):
    """The tool ran and its result is a failure (an unexpected status, a value that did not match)."""


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# ------------------------------------------------------------------------------------------------ parameters

@dataclass(frozen=True)
class Param:
    name: str
    type: str  # string | integer | number | boolean | array | object
    description: str
    default: Any = REQUIRED
    items: str | None = None  # array item type
    enum: tuple[Any, ...] | None = None
    minimum: float | None = None
    maximum: float | None = None

    @property
    def required(self) -> bool:
        return self.default is REQUIRED

    def schema(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type, "description": self.description}
        if self.type == "array":
            out["items"] = {"type": self.items} if self.items and self.items != "any" else {}
        if self.enum:
            out["enum"] = list(self.enum)
        if self.minimum is not None:
            out["minimum"] = self.minimum
        if self.maximum is not None:
            out["maximum"] = self.maximum
        if not self.required and self.default is not None:
            out["default"] = self.default
        return out

    def coerce(self, value: Any) -> Any:
        """Accept JSON values (MCP) and strings (CLI --set k=v)."""
        if value is None:
            return None
        t = self.type
        try:
            if t == "string":
                value = value if isinstance(value, str) else str(value)
            elif t == "integer":
                if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
                    raise ValueError
                value = int(value)
            elif t == "number":
                if isinstance(value, bool):
                    raise ValueError
                value = float(value)
            elif t == "boolean":
                if isinstance(value, str):
                    if value.lower() not in ("true", "false", "1", "0", "yes", "no"):
                        raise ValueError
                    value = value.lower() in ("true", "1", "yes")
                else:
                    value = bool(value)
            elif t == "array":
                if isinstance(value, str):
                    text = value.strip()
                    value = json.loads(text) if text.startswith("[") else [v.strip() for v in text.split(",") if v.strip()]
                if not isinstance(value, list):
                    raise ValueError
                if self.items == "integer":
                    value = [int(v) for v in value]
                elif self.items == "number":
                    value = [float(v) for v in value]
                elif self.items == "string":
                    value = [str(v) for v in value]
            elif t == "object":
                if isinstance(value, str):
                    value = json.loads(value)
                if not isinstance(value, dict):
                    raise ValueError
        except (TypeError, ValueError) as exc:
            raise ToolError(f"parameter {self.name}: expected {t}, got {value!r}") from exc
        if self.enum and value not in self.enum:
            raise ToolError(f"parameter {self.name}: {value!r} is not one of {', '.join(map(str, self.enum))}")
        if self.minimum is not None and isinstance(value, (int, float)) and value < self.minimum:
            raise ToolError(f"parameter {self.name}: {value} < {self.minimum}")
        if self.maximum is not None and isinstance(value, (int, float)) and value > self.maximum:
            raise ToolError(f"parameter {self.name}: {value} > {self.maximum}")
        return value


@dataclass(frozen=True)
class ToolSpec:
    name: str
    service: str
    summary: str
    side_effect: str
    params: tuple[Param, ...]
    run: Callable[["ToolContext"], None]
    requires: tuple[str, ...] = ()  # object kinds that must exist first (the dependency graph)
    produces: tuple[str, ...] = ()  # object kinds it leaves behind
    cleanup: str | None = None  # the tool that undoes it
    operations: tuple[str, ...] = ()  # service.operationId it may send
    component: str | None = None  # components/<name>.yaml it implements (None: new tool)
    types: tuple[str, ...] = ()  # test types it serves (matrix)
    ec_only: bool = False  # tenant-wide or disruptive: EC accounts in qa2 only
    notes: str = ""

    def input_schema(self) -> dict[str, Any]:
        props = {p.name: p.schema() for p in self.params}
        return {"type": "object", "properties": props, "required": [p.name for p in self.params if p.required],
                "additionalProperties": False}

    def bind(self, raw: dict[str, Any] | None) -> dict[str, Any]:
        raw = dict(raw or {})
        known = {p.name for p in self.params}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ToolError(f"{self.name}: unknown parameter(s) {', '.join(unknown)}. Known: {', '.join(sorted(known)) or '-'}.")
        out: dict[str, Any] = {}
        for p in self.params:
            if p.name in raw and raw[p.name] is not None:
                out[p.name] = p.coerce(raw[p.name])
            elif p.required:
                raise ToolError(f"{self.name}: missing parameter {p.name} ({p.description}).")
            else:
                out[p.name] = p.default
        return out

    def describe(self) -> str:
        flags = self.side_effect + (", EC only" if self.ec_only else "")
        lines = [f"{self.name}  [{self.service}, {flags}]", f"  {self.summary}"]
        if self.requires:
            lines.append(f"  requires : {', '.join(self.requires)}")
        if self.produces:
            lines.append(f"  produces : {', '.join(self.produces)}")
        if self.cleanup:
            lines.append(f"  cleanup  : {self.cleanup}")
        if self.operations:
            lines.append(f"  sends    : {', '.join(self.operations)}")
        lines.append(f"  manifest : components/{self.component}.yaml" if self.component else "  manifest : - (new tool)")
        if self.types:
            lines.append(f"  types    : {', '.join(self.types)}")
        lines.append("  params   :")
        for p in self.params:
            default = "required" if p.required else f"default {json.dumps(p.default)}"
            lines.append(f"    {p.name:<18} {p.type:<8} {default:<30} {p.description}")
        if self.notes:
            lines.append(f"  notes    : {self.notes}")
        return "\n".join(lines)


# ------------------------------------------------------------------------------------------------ results

@dataclass
class Outcome:
    key: str
    status: int | None
    ok: bool
    elapsed_ms: float = 0.0
    attempts: int = 1
    data: Any = None
    body: str = ""
    request_id: str | None = None
    error_id: str | None = None
    dry: bool = False
    note: str = ""
    planned: PlannedCall | None = None
    size: int = 0  # bytes of the answer (text bodies are withheld: their length is still known)


@dataclass
class ToolResult:
    tool: str
    session: str
    live: bool
    status: str = "planned"  # planned | ok | fail | refused
    where: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    created: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[dict[str, Any]] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    checks: list[dict[str, Any]] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    requests: list[dict[str, Any]] = field(default_factory=list)  # dry run: the exact requests
    metrics: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, list[str]] = field(default_factory=lambda: {"request_ids": [], "error_ids": []})
    error: str | None = None
    notes: list[str] = field(default_factory=list)

    FIELDS = ("tool", "session", "live", "status", "where", "params", "created", "deleted", "outputs", "checks", "calls",
              "requests", "metrics", "evidence", "error", "notes")

    def as_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.FIELDS}

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "planned")


# ------------------------------------------------------------------------------------------------ evidence ids

_ID_KEYS = re.compile(r"(?i)^(request|error|correlation|trace)[-_]?id$")
_HEADER_KEYS = re.compile(r"(?i)^(x-)?(request|correlation|trace|pros-request)[-_]?id$")
_LOGGED_ID = re.compile(r"\(ID[: ]+([0-9a-fA-F]{12,32})\)")
_PREFIXED_ID = re.compile(r"\b([A-Z]{2,6}-[0-9a-f]{12,32})\b")


def evidence_ids(res: ApiResult | None) -> tuple[str | None, str | None]:
    """(request id, error id) of a response: JSON keys requestID/errorID..., headers x-request-id..., the '(ID x)' of
    the services' 5xx text and prefixed ids such as DIM-b453faca487c00da. Ids only; nothing else is kept."""
    if res is None:
        return None, None
    request_id = error_id = None
    data = res.data
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, (str, int)) and not isinstance(value, bool) and _ID_KEYS.match(str(key)):
                if str(key).lower().startswith("error"):
                    error_id = error_id or str(value)
                else:
                    request_id = request_id or str(value)
    for key, value in (res.headers or {}).items():
        if _HEADER_KEYS.match(key) and value:
            request_id = request_id or value
    text = res.body or ""
    m = _LOGGED_ID.search(text)
    if m and (not error_id or not re.search(r"[0-9a-f]{8}", error_id)):
        error_id = m.group(1)
    m = _PREFIXED_ID.search(text)
    if m and not request_id:
        request_id = m.group(1)
    return request_id, error_id


# ------------------------------------------------------------------------------------------------ context

class ToolContext:
    """What a tool sees: its bound parameters, the session, the guarded client and the recorders. In a dry run every
    call is planned through the same guards and listed with its exact request; nothing is sent."""

    def __init__(self, spec: ToolSpec, params: dict[str, Any], session: "Session", client: GenericClient, live: bool,
                 invocation: int, *, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.spec = spec
        self.session = session
        self.client = client
        self.live = live
        self.invocation = invocation
        self._sleep = sleep
        self.clock = clock
        self.waited_ms = 0.0  # backoff and retry waits (not service time, not local work)
        self._known: str | None = None  # verified-behavior id of a known answer for the call in flight (ToolContext.call)
        self._known_if: Callable[[ApiResult], bool] | None = None  # which answers that id covers (default: any 5xx)
        self.params = {k: self.render(v) for k, v in params.items()}
        self.result = ToolResult(spec.name, session.tag, live, params=self.params, where=session.where())
        self.ttc: dict[str, float] = {}

    def sleep(self, seconds: float) -> None:
        self.waited_ms += seconds * 1000
        self._sleep(seconds)

    # ---------------------------------------------------------------- helpers
    @property
    def tag(self) -> str:
        return self.session.tag

    def render(self, value: Any) -> Any:
        if isinstance(value, str):
            return _TAG.sub(self.session.tag, value)
        if isinstance(value, list):
            return [self.render(v) for v in value]
        if isinstance(value, dict):
            return {self.render(k) if isinstance(k, str) else k: self.render(v) for k, v in value.items()}
        return value

    def placeholder(self, var: str) -> str:
        return f"{DRY_PREFIX}-{self.spec.name}-{var}"

    def note(self, text: str) -> None:
        self.result.notes.append(text)

    def output(self, key: str, value: Any) -> None:
        self.result.outputs[key] = value

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.result.checks.append({"check": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    def require(self, kind: str, name: str, *, delete: bool = False) -> dict[str, Any]:
        """The ledger record of an object this session created (2xx create, same tenant and account), or ToolError.
        Delete and update targets come only from here: never from a list or a search (user decision 2026-11-28).
        delete=True: an object whose delete was already sent in this session is refused (a delete is sent once; a failed
        one follows the approved-cleanup flow)."""
        ledger = self.session.ledger()
        found = ledger.find(kind, name, target=self.client.target)
        if found is None:
            raise ToolError(f"{self.spec.name}: {kind} {name!r} is not in the ledger of session {self.tag} (only objects this "
                            "session created, with a 2xx create by the same account and tenant, can be changed or deleted).")
        if delete and ledger.attempted(found):
            raise ToolError(f"{self.spec.name}: a delete of {kind} {name!r} was already sent in session {self.tag}: it is never "
                            "sent again; a remaining object follows the approved-cleanup flow (user decisions 2026-11-27).")
        return found

    def fail(self, message: str) -> None:
        raise ToolFailure(message)

    def claim(self, name: str) -> None:
        """An upsert by path (PUT /.../{name}) creates its own anchor: the tool claims the name it is about to create. Only
        a name with this session's exact run tag can be claimed; the ledger records it after the 2xx."""
        if self.tag not in (name or ""):
            raise ToolError(f"{self.spec.name}: {name!r} does not carry the session's run tag {self.tag}: it cannot be created.")
        pending = getattr(self.client, "pending_names", None)
        if pending is not None:
            pending.add(name)

    # ---------------------------------------------------------------- calls
    def plan(self, key: str, *, path: dict | None = None, query: dict | None = None, body: Any = None,
             headers: dict | None = None) -> PlannedCall:
        service, _, op_id = key.partition(".")
        planned = self.client.plan(service, op_id, path=path, query=query, body=body, headers=headers)
        if planned.disruptive and not self.spec.ec_only:
            raise GuardError(f"{planned.operation.key} changes tenant-wide behavior: only EC tools (EC accounts, qa2) send it.")
        return planned

    def call(self, key: str, *, path: dict | None = None, query: dict | None = None, body: Any = None,
             headers: dict | None = None, expect: tuple[int, ...] | list[int] | None = None, retry_on: tuple[int, ...] = (),
             attempts: int = 1, delay_s: float = 2.0, once: bool = False, label: str | None = None,
             max_chars: int = 600, known: str | None = None,
             known_if: Callable[[ApiResult], bool] | None = None) -> Outcome:
        """Send one operation (live) or plan it (dry run). retry_on: statuses that mean 'not yet' (propagation, a level
        created a moment ago); the call is repeated up to `attempts` times with `delay_s`. once=True (deletes): sent
        exactly once, never retried on an answer; only a request that got no HTTP answer is sent again once on a new
        connection (the object is still this session's own). known: the verified-behavior id of a known answer of this
        tenant for this route; such an answer is recorded as known, not as a failure. known_if: which unexpected answers
        that id covers (default: any 5xx; a documented 4xx the tool accepts needs its own predicate)."""
        planned = self.plan(key, path=path, query=query, body=body, headers=headers)
        label = label or planned.operation.operation_id
        statuses = tuple(expect or openapi.success_statuses(planned.operation))
        if not self.live:
            entry: dict[str, Any] = {"label": label, "request": planned.describe(), "expect": list(statuses)}
            if planned.body is not None:
                entry["body"] = planned.body
            if once:
                entry["once"] = True
            self.result.requests.append(entry)
            return Outcome(planned.operation.key, None, True, dry=True, planned=planned)
        attempts = 1 if once else max(1, attempts)
        outcome = Outcome(planned.operation.key, None, False, planned=planned)
        self._known, self._known_if = known, known_if
        try:
            for attempt in range(1, attempts + 1):
                res, note = self._send(planned, label, attempt, once, max_chars, statuses)
                if res is None:
                    outcome = Outcome(planned.operation.key, None, False, attempts=attempt, note=note, planned=planned)
                    if not once and attempt < attempts:
                        self.sleep(delay_s)
                        continue
                    break
                rid, eid = evidence_ids(res)
                outcome = Outcome(planned.operation.key, res.status, res.status in statuses, res.elapsed_ms, attempt, res.data,
                                  res.body, rid, eid, note=note, planned=planned, size=res.size)
                if outcome.ok or res.status not in retry_on or attempt == attempts:
                    break
                self.sleep(delay_s)
        finally:
            self._known, self._known_if = None, None
        return outcome

    def _send(self, planned: PlannedCall, label: str, attempt: int, once: bool, max_chars: int,
              statuses: tuple[int, ...] | None = None, met: Callable[[ApiResult], bool] | None = None
              ) -> tuple[ApiResult | None, str]:
        try:
            res = self.client.call(planned, max_chars=max_chars)
            self._record(planned, label, attempt, res, "", statuses, met)
            return res, ""
        except httpx.TransportError as exc:
            first = type(exc).__name__
            self._record(planned, label, attempt, None, first, statuses)
            if not once:
                return None, first
            self.client.http.close()
            try:
                res = self.client.call(planned, max_chars=max_chars)
                note = f"{first}, sent again on a new connection"
                self._record(planned, label, attempt, res, note, statuses, met)
                return res, note
            except httpx.HTTPError as again:
                note = f"{first}, then {type(again).__name__} on a new connection"
                self._record(planned, label, attempt, None, note, statuses)
                return None, note
        except httpx.HTTPError as exc:
            self._record(planned, label, attempt, None, type(exc).__name__, statuses)
            return None, type(exc).__name__

    def _record(self, planned: PlannedCall, label: str, attempt: int, res: ApiResult | None, note: str,
                statuses: tuple[int, ...] | None = None, met: Callable[[ApiResult], bool] | None = None) -> None:
        """One call metric (result, ledger). ok: the answer was one the call expects (None for readiness reads, whose
        'not yet' answers are not failures; a timeout is a failed check of the tool). A readiness read whose answer met
        the tool's condition (`met`) is ok: the operation answered as the tool expects, so it counts as verified."""
        rid, eid = evidence_ids(res)
        last = self.client.http.calls[-1] if self.client.http.calls else None
        ok = None if statuses is None else (res is not None and res.status in statuses)
        if ok is None and met is not None and res is not None and met(res):
            ok = True
        metric = {
            "when": now_utc(), "tool": self.spec.name, "invocation": self.invocation, "label": label,
            "op": planned.operation.key, "method": planned.operation.method, "route": planned.operation.path,
            "status": res.status if res is not None else None,
            "ms": round(res.elapsed_ms, 1) if res is not None else (round(last.elapsed_ms, 1) if last else None),
            "bytes": res.size if res is not None else None, "attempt": attempt,
            "request_id": rid, "error_id": eid, "note": note, "ok": ok,
        }
        known, covers = self._known, self._known_if or (lambda r: r.status >= 500)
        if known and statuses is not None and not metric["ok"] and res is not None and covers(res):
            metric["known"], metric["note"] = True, f"KNOWN {known}"
        self.result.calls.append(metric)
        unexpected = res is None or res.status >= 500 or (statuses is not None and res.status not in statuses)
        if unexpected:  # evidence = ids of answers the tool did not expect (an expected 404 is not an error)
            for key, value in (("request_ids", rid), ("error_ids", eid)):
                if value and value not in self.result.evidence[key]:
                    self.result.evidence[key].append(value)
        self.session.append({"type": "call", **metric})

    # ---------------------------------------------------------------- readiness (propagation)
    def poll(self, consumer: str, key: str, *, path: dict | None = None, query: dict | None = None, body: Any = None,
             headers: dict | None = None, until: Callable[[Outcome], bool] | None = None, timeout_s: float = 60.0,
             label: str | None = None, soft: bool = False) -> Outcome | None:
        """Read until consistent, with backoff 1, 2, 4, 8... s and `timeout_s` at most: time_to_consistency_ms for the
        consumer service. Past the limit: a failed 'consistent:<service>' check ('propagation timeout', a finding when it
        reproduces). soft=True: recorded, but the tool does not fail on it."""
        until = until or (lambda o: o.status == 200)
        label = f"{READY_PREFIX}{consumer}:{label or key.partition('.')[2]}"
        planned = self.plan(key, path=path, query=query, body=body, headers=headers)
        if planned.kind != "read":
            raise GuardError(f"{planned.operation.key}: readiness checks only read.")
        if not self.live:
            self.result.requests.append({"label": label, "request": planned.describe(),
                                         "until": f"consistent within {timeout_s:.0f} s (backoff 1, 2, 4... s)"})
            return None
        self.client.tokens.token(planned.operation.service)  # the token request is not part of the time to consistency
        started = self.clock()
        delay = 1.0
        waited = 0.0
        last: Outcome | None = None
        polls = 0
        while True:
            polls += 1

            def met(res: ApiResult, n: int = polls) -> bool:
                rid_, eid_ = evidence_ids(res)
                return bool(until(Outcome(planned.operation.key, res.status, False, res.elapsed_ms, n, res.data, res.body,
                                          rid_, eid_, planned=planned, size=res.size)))

            res, note = self._send(planned, label, polls, False, 300, met=met)
            if res is not None:
                rid, eid = evidence_ids(res)
                last = Outcome(planned.operation.key, res.status, False, res.elapsed_ms, polls, res.data, res.body, rid, eid,
                               note=note, planned=planned, size=res.size)
                if until(last):
                    last.ok = True
                    ms = round(max(self.clock() - started, waited) * 1000)
                    self.ttc[consumer] = max(self.ttc.get(consumer, 0), ms)
                    self.check(f"consistent:{consumer}", True, f"{label}: {ms} ms, {polls} read(s)")
                    return last
            if max(self.clock() - started, waited) + delay > timeout_s:
                break
            self.sleep(delay)
            waited += delay
            delay = min(delay * 2, 30.0)
        status = last.status if last else None
        self.check(f"consistent:{consumer}", soft, f"propagation timeout: {label} not consistent after {timeout_s:.0f} s "
                   f"({polls} reads, last status {status})" + (" (soft: reported, not failed)" if soft else ""))
        return last

    # ---------------------------------------------------------------- captures and ledger
    def capture(self, outcome: Outcome, expr: str | list[str], var: str, *, required: bool = True) -> str | None:
        """A value from a response (live) or its placeholder (dry run; for a create the placeholder stands for the id
        this session's create returns, so later planned calls on it pass the guard). required=False returns None when
        the answer lacks it (creates: the object is recorded in the ledger either way)."""
        if outcome.dry:
            value = self.placeholder(var)
            if outcome.planned is not None and is_create(outcome.planned.operation):
                self.client.owned_ids.add(value)
            return value
        options = expr if isinstance(expr, list) else [expr]
        for option in options:
            try:
                return str(extract(outcome.data, option))
            except Unresolved:
                continue
        if not required:
            self.note(f"{outcome.key} answered {outcome.status} without {' | '.join(options)}")
            return None
        raise ToolFailure(f"{outcome.key} answered {outcome.status} without {' | '.join(options)}.")

    def created(self, kind: str, name: str, outcome: Outcome, *, id: str | None = None, parent: dict | None = None,
                cleanup: tuple[str, dict] | None = None, delete: dict | None = None, names: list[str] | None = None,
                extra: dict | None = None) -> bool:
        """Record an object the session created (live: only after a 2xx; returns whether it was recorded). cleanup =
        (tool, params) that removes it at session close; delete = the single DELETE that removes it (used by the
        approved-cleanup flow)."""
        status = outcome.status
        if self.live and not (isinstance(status, int) and 200 <= status < 300):
            return False
        target = self.client.target
        sa = target.service_account
        record: dict[str, Any] = {
            "type": "create", "when": now_utc(), "tool": self.spec.name, "invocation": self.invocation, "kind": kind,
            "name": name, "id": id, "names": names, "parent": parent, "op": outcome.key, "status": status,
            "planned": not self.live, "account": sa.name, "account_id": sa.id, "tenant_id": sa.tenant_id,
            "environment_id": sa.environment_id, "realm": target.realm,
            "cleanup": {"tool": cleanup[0], "params": cleanup[1]} if cleanup else None, "delete": delete, **(extra or {}),
        }
        record = {k: v for k, v in record.items() if v is not None or k == "status"}
        self.result.created.append({k: record[k] for k in ("kind", "name", "id", "parent") if k in record}
                                   | ({"count": len(names)} if names else {}))
        if id:
            self.client.owned_ids.add(id)
        pending = getattr(self.client, "pending_names", None)
        if pending is not None:
            pending.add(name)
            pending.update(names or [])
        self.session.append(record)
        return True

    def snapshot(self, what: str, value: Any, outcome: Outcome) -> None:
        """Record the value of a tenant setting before a tenant-wide change (D2); the change is refused without it."""
        record = {"type": "snapshot", "when": now_utc(), "tool": self.spec.name, "invocation": self.invocation,
                  "what": what, "value": value, "status": outcome.status, "planned": not self.live}
        snaps = getattr(self.client, "snapshots", None)
        if snaps is not None:
            snaps.add(what)
        self.output(f"snapshot:{what}", value)
        self.session.append(record)

    def deleted(self, kind: str, name: str, outcome: Outcome, *, gone: bool | None, parent: dict | None = None) -> None:
        record = {"type": "delete", "when": now_utc(), "tool": self.spec.name, "invocation": self.invocation, "kind": kind,
                  "name": name, "parent": parent, "op": outcome.key, "status": outcome.status, "gone": gone,
                  "planned": not self.live, "ms": round(outcome.elapsed_ms, 1), "error_id": outcome.error_id,
                  "request_id": outcome.request_id}
        self.result.deleted.append({"kind": kind, "name": name, "status": outcome.status, "gone": gone})
        self.session.append({k: v for k, v in record.items() if v is not None or k in ("status", "gone")})


# ------------------------------------------------------------------------------------------------ metrics

def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo), 1)


def summarize_calls(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """p50/p90/p95/p99/max per operation, error rate (5xx or no answer), retries (repeated non-readiness calls) and
    readiness reads."""
    per: dict[str, list[float]] = {}
    errors = 0
    for c in calls:
        if c.get("ms") is not None:
            per.setdefault(c["op"], []).append(float(c["ms"]))
        status = c.get("status")
        if status is None or status >= 500:
            errors += 1
    ready = [c for c in calls if str(c.get("label", "")).startswith(READY_PREFIX)]
    ops = {op: {"n": len(v), "p50": percentile(v, .5), "p90": percentile(v, .9), "p95": percentile(v, .95),
                "p99": percentile(v, .99), "max": max(v)} for op, v in sorted(per.items())}
    return {"calls": len(calls), "errors_5xx_or_none": errors,
            "error_rate": round(errors / len(calls), 4) if calls else 0.0,
            "retries": sum(1 for c in calls if (c.get("attempt") or 1) > 1 and c not in ready),
            "readiness_reads": len(ready), "operations": ops}
