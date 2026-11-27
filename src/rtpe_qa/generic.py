"""Generic client: call any operation of the six OpenAPI specs by service + operationId.

Every call goes through the same guards as the dedicated components:
- DRY_RUN (Http refuses to send; the CLI shows the plan instead);
- realm / tier / suite / service-account resolution (done by resolve_target before this module);
- read operations (GET/HEAD and allowlisted POSTs) are allowed in any resolved target;
- writes and deletes: only in safe realms, only with a run tag, only on objects this run created
  (DataGuard), never bulk / tenant-wide (forbidden patterns), disruptive ones only with an EC account.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import quote

from . import catalog, openapi
from .auth import TokenProvider
from .http import Http
from .protected import DataGuard, ProtectedDataError
from .redact import redact_body
from .target import GuardError, Target

_ID_PARAM = re.compile(r"(?i)(^|[-_])id$|ID$|Id$")
_NAME_SUFFIX = re.compile(r"(?i)^.*(name|code)$")


def _is_name_key(key: str) -> bool:
    keys = {k.lower() for k in catalog.load("generic-client").get("body_name_keys", ["name", "code"])}
    return key.lower() in keys or bool(_NAME_SUFFIX.match(key))


@dataclass(frozen=True)
class PlannedCall:
    operation: openapi.Operation
    kind: str  # read | write | delete
    disruptive: bool
    url: str
    query: dict[str, str]
    body: Any
    notes: tuple[str, ...] = ()
    headers: Mapping[str, str] = field(default_factory=dict)

    def describe(self) -> str:
        q = ("?" + "&".join(f"{k}={v}" for k, v in self.query.items())) if self.query else ""
        flags = [self.kind] + (["disruptive"] if self.disruptive else [])
        extra = "".join(f"  {k}: {v}" for k, v in self.headers.items())
        return f"{self.operation.method} {self.url}{q}{extra}   [{self.operation.key}, {', '.join(flags)}]"


@dataclass
class ApiResult:
    status: int
    elapsed_ms: float
    body: str  # redacted, truncated (for display)
    data: Any = None  # parsed JSON (for checks and captures; never logged as is)
    headers: dict[str, str] = field(default_factory=dict)


def _is_id_param(name: str) -> bool:
    return bool(_ID_PARAM.search(name))


def _body_names(body: Any) -> list[str]:
    """Identifier-like string values that name the object(s) a body writes.

    A dict with its own name/code/id: only those (nested lists such as columns or elements are parts of the
    object, not other objects). A dict without one (e.g. {"currencies": [...]}, {"nodes": [...]}): the
    elements of its lists. A list: its elements.
    """

    def own(obj: Any) -> list[str]:
        if not isinstance(obj, dict):
            return []
        return [v for k, v in obj.items() if isinstance(v, str) and _is_name_key(k)]

    if isinstance(body, dict):
        names = own(body)
        if names:
            return names
        found: list[str] = []
        for value in body.values():
            if isinstance(value, list):
                for element in value:
                    found.extend(own(element))
        return found
    if isinstance(body, list):
        return [n for element in body for n in own(element)]
    return []


@dataclass
class GenericClient:
    target: Target
    http: Http
    tokens: TokenProvider
    guard: DataGuard | None = None
    owned_ids: set[str] = field(default_factory=set)

    # ------------------------------------------------------------------ planning (no network)

    def plan(
        self,
        service: str,
        operation_id: str,
        *,
        path: Mapping[str, str] | None = None,
        query: Mapping[str, str] | None = None,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> PlannedCall:
        op = openapi.find(service, operation_id)
        path = {k: str(v) for k, v in (path or {}).items()}
        query = {k: str(v) for k, v in (query or {}).items()}
        headers = {k: str(v) for k, v in (headers or {}).items()}
        kind = openapi.classify(op)
        disruptive = openapi.is_disruptive(op)

        declared_path = set(op.path_params)
        declared_query = {p.name for p in op.params if p.where == "query"}
        declared_headers = {p.name.lower(): p.name for p in op.params if p.where == "header"}
        unknown = (set(path) - declared_path) | (set(query) - declared_query)
        unknown |= {h for h in headers if h.lower() not in declared_headers}
        if unknown:
            raise GuardError(
                f"{op.key}: unknown parameter(s) {', '.join(sorted(unknown))}. "
                f"Path: {', '.join(sorted(declared_path)) or '-'}; query: {', '.join(sorted(declared_query)) or '-'}; "
                f"headers: {', '.join(sorted(declared_headers.values())) or '-'}."
            )
        if any(h.lower() == "authorization" for h in headers):
            raise GuardError("The Authorization header is set by the agent; do not pass it.")
        missing = [n for n in op.path_params if n not in path]
        missing += [p.name for p in op.params if p.where == "query" and p.required and p.name not in query]
        if missing:
            raise GuardError(f"{op.key}: missing required parameter(s) {', '.join(missing)}.")
        if op.has_body and op.body_required and body is None:
            raise GuardError(f"{op.key}: this operation needs a JSON body.")
        if body is not None and not op.has_body:
            raise GuardError(f"{op.key}: this operation takes no body.")

        notes = self._check_guards(op, kind, disruptive, path, body)
        url = self.target.service_base_url(op.service) + _fill(op.path, path)
        return PlannedCall(op, kind, disruptive, url, query, body, tuple(notes), headers)

    def _check_guards(
        self, op: openapi.Operation, kind: str, disruptive: bool, path: Mapping[str, str], body: Any
    ) -> list[str]:
        forbidden = openapi.is_forbidden(op)
        if forbidden:
            raise ProtectedDataError(
                f"{op.key} refused: bulk or tenant-wide operation (matches {forbidden!r}). Delete by name only what this run created."
            )
        if kind == "read":
            return []
        if self.target.tier != "safe":
            raise GuardError(f"{op.key} writes data: refused in a {self.target.tier} realm (only read operations through the generic client).")
        if self.target.suite == "health":
            raise GuardError(f"{op.key} writes data: not allowed in a health (read-only) target.")
        if disruptive and self.target.suite != "heavy":
            raise GuardError(
                f"{op.key} changes tenant-wide behavior (indexing, versions, configuration): it needs an EC account "
                "(qa2 only), i.e. a target resolved with suite 'heavy'."
            )
        if self.guard is None:
            raise GuardError(f"{op.key} writes data: a run tag is required (rtpe-qa run-tag, then --run-tag).")
        notes = [f"run tag {self.guard.run_tag}"]
        if kind == "delete" and not op.path_params:
            self.guard.check_bulk(f"{op.key} (DELETE without an object in the path)")
        self._check_ownership(op, path, body)
        return notes

    def _check_ownership(self, op: openapi.Operation, path: Mapping[str, str], body: Any) -> None:
        assert self.guard is not None
        skip = set(catalog.load("generic-client")["non_object_path_params"])
        objects = [n for n in op.path_params if n not in skip]
        if objects:
            first = objects[0]  # children (nodes, items, labels) inherit the ownership of the first object
            value = str(path[first])
            if _is_id_param(first):
                if value not in self.owned_ids and not self.guard.owns(value):
                    raise ProtectedDataError(
                        f"{op.key} refused: id {value!r} was not created by this run. "
                        "Pass --owned-id only for ids this run created (ids from create responses are tracked automatically)."
                    )
            else:
                self.guard.check_write(_kind_of(op), value, op=f"{op.method} {op.key}")
            return
        names = _body_names(body)
        if not names:
            raise ProtectedDataError(
                f"{op.key} refused: cannot prove the object belongs to this run (no object in the path and no name/code in the body)."
            )
        for name in names:
            self.guard.check_write(_kind_of(op), name, op=f"{op.method} {op.key}")

    # ------------------------------------------------------------------ execution

    def call(self, planned: PlannedCall, *, max_chars: int = 2000, auth: str | None = "default") -> ApiResult:
        """auth: 'default' = token of the operation's service; None = no Authorization header (security tests);
        any other string is sent verbatim as the bearer value (security tests with malformed tokens)."""
        op = planned.operation
        headers = dict(planned.headers)
        if auth == "default":
            headers["Authorization"] = f"Bearer {self.tokens.token(op.service)}"
        elif auth is not None:
            headers["Authorization"] = f"Bearer {auth}"
        response = self.http.request(
            op.method, planned.url, headers=headers, params=planned.query or None, json=planned.body
        )
        record = self.http.calls[-1]
        if planned.kind != "read" and 200 <= response.status_code < 300:
            self._track_ids(response)
        try:
            data = response.json() if response.content else None
        except ValueError:
            data = None
        return ApiResult(
            response.status_code, record.elapsed_ms, redact_body(response.content, max_chars), data, dict(response.headers)
        )

    def _track_ids(self, response: Any) -> None:
        try:
            data = response.json()
        except ValueError:
            return
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict):
                for key in ("id", "dimID", "tableId", "methodId"):
                    if isinstance(item.get(key), str):
                        self.owned_ids.add(item[key])


def _kind_of(op: openapi.Operation) -> str:
    text = f"{op.path} {op.operation_id}".lower()
    for kind in ("dimension", "lookup", "table", "method", "currency", "unit"):
        if kind in text:
            return {"table": "lookup", "method": "pricing_method"}.get(kind, kind)
    return "object"


def _fill(template: str, values: Mapping[str, str]) -> str:
    return re.sub(r"\{([^}]+)\}", lambda m: quote(str(values[m.group(1)]), safe=";=,"), template)


def parse_kv(pairs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise GuardError(f"Expected key=value, got {pair!r}.")
        key, value = pair.split("=", 1)
        out[key] = value
    return out


def parse_body(inline: str | None, file: str | None) -> Any:
    if inline and file:
        raise GuardError("Use --body or --body-file, not both.")
    if file:
        with open(file, "r", encoding="utf-8") as handle:
            inline = handle.read()
    if inline is None:
        return None
    try:
        return json.loads(inline)
    except ValueError as exc:
        hint = ""
        if file is None and '"' not in inline and any(c in inline for c in "{["):
            hint = (
                " The double quotes seem to have been removed by the shell (Windows PowerShell does that when it passes"
                ' arguments to a program). Use --body-file <file.json>, or escape them: --body \'{\\"batchItems\\":[]}\'.'
            )
        raise GuardError(f"The body is not valid JSON: {exc}.{hint}") from exc
