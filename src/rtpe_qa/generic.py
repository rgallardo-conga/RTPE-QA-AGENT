"""Generic client: call any operation of the six OpenAPI specs by service + operationId.

Every call goes through the same guards as the dedicated components:
- DRY_RUN (Http refuses to send; the CLI shows the plan instead);
- realm / tier / suite / service-account resolution (done by resolve_target before this module);
- read operations (GET/HEAD and allowlisted POSTs) are allowed in any resolved target;
- writes and deletes: only in safe realms, only with the run tag this run generated, only on objects this run
  created (DataGuard; ids count only when this run's create calls return them), never bulk / tenant-wide (forbidden
  patterns), disruptive ones only with an EC account. Children (nodes, items, labels) of an object this run created
  belong to the run: a brand-new object only holds what the run put in it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import quote

from . import catalog, openapi, pause
from .auth import TokenProvider
from .http import Http
from .protected import DataGuard, ProtectedDataError, probe_uuid
from .redact import redact_body
from .target import GuardError, Target

_ID_PARAM = re.compile(r"(?i)(^|[-_])id$|ID$|Id$")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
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
    media: str | None = None  # content type of the body
    probe: bool = False  # security probe: may never be sent with the operation's own valid token

    def describe(self) -> str:
        q = ("?" + "&".join(f"{k}={v}" for k, v in self.query.items())) if self.query else ""
        flags = [self.kind] + (["disruptive"] if self.disruptive else []) + (["probe"] if self.probe else [])
        extra = "".join(f"  {k}: {v}" for k, v in self.headers.items())
        return f"{self.operation.method} {self.url}{q}{extra}   [{self.operation.key}, {', '.join(flags)}]"


@dataclass
class ApiResult:
    status: int
    elapsed_ms: float
    body: str  # redacted, truncated (for display)
    data: Any = None  # parsed JSON (for checks and captures; never logged as is)
    headers: dict[str, str] = field(default_factory=dict)
    size: int = 0  # bytes of the response body


def _is_id_param(name: str) -> bool:
    return bool(_ID_PARAM.search(name))


def _body_names(body: Any) -> list[str]:
    """Identifier-like string values that name the object(s) a body writes.

    A dict with its own name/code/id: only those (nested lists such as columns or elements are parts of the
    object, not other objects). A dict without one (e.g. {"currencies": [...]}, {"nodes": [...]}): the
    elements of its lists, and the strings of lists under a name-list key ({"uom": ["A", "B"]}).
    A list: its elements. A plain-text body: the text itself (it is the name).
    """
    list_keys = {k.lower() for k in catalog.load("generic-client").get("body_name_list_keys", [])}
    nested = {k.lower() for k in catalog.load("generic-client").get("body_name_nested_keys", [])}

    def own(obj: Any) -> list[str]:
        if not isinstance(obj, dict):
            return []
        names = [v for k, v in obj.items() if isinstance(v, str) and _is_name_key(k)]
        for key, value in obj.items():  # {"key": {"origin": "M", "target": "CM"}} names a unit conversion
            if key.lower() in nested and isinstance(value, dict):
                names += [v for k, v in value.items() if isinstance(v, str) and _is_name_key(k)]
        return names

    if isinstance(body, str):
        return [body]
    if isinstance(body, dict):
        names = own(body)
        if names:
            return names
        found: list[str] = []
        for key, value in body.items():
            if isinstance(value, list):
                for element in value:
                    if isinstance(element, str) and key.lower() in list_keys:
                        found.append(element)
                    found.extend(own(element))
        return found
    if isinstance(body, list):
        return [n for element in body for n in own(element)]
    return []


def object_params(op: openapi.Operation) -> list[str]:
    """Path parameters that name objects (the first one anchors the ownership of the whole request)."""
    skip = set(catalog.load("generic-client")["non_object_path_params"])
    return [n for n in op.path_params if n not in skip]


def anchor_names(op: openapi.Operation, body: Any) -> list[str]:
    """New names a write gives to its anchor object: the text of a rename (PUT /dimensions/name/{d}/name) or the
    top-level name/code of an update of the object itself (PUT /table/name/{t}). They must carry the run tag."""
    objects = object_params(op)
    if op.method not in ("PUT", "PATCH", "POST") or len(objects) != 1:
        return []
    tail = op.path.rstrip("/")
    if tail.endswith("{" + objects[0] + "}/name") and isinstance(body, str):
        return [body]
    if tail.endswith("{" + objects[0] + "}") and isinstance(body, dict):
        return [v for k, v in body.items() if isinstance(v, str) and _is_name_key(k)]
    return []


def tenant_wide(op: openapi.Operation) -> bool:
    """Writes that change configuration for the whole tenant even when they name something (product dimension,
    iteration limits, unit catalog versions, the global search index): never sent, not even as a probe."""
    if openapi.classify(op) == "read":
        return False
    return any(re.search(p, op.path) for p in catalog.load("generic-client").get("tenant_wide_paths", []))


def ownable(op: openapi.Operation) -> bool:
    """A write/delete the guards can tie to objects of the run: an object in the path, or names in the body."""
    if openapi.classify(op) == "read":
        return True
    if tenant_wide(op):
        return False
    if object_params(op):
        return True
    if op.method == "DELETE":
        return False
    if openapi.request_media(op) == "text/plain":
        return True
    skeleton = _skeleton(op)
    return bool(skeleton is not None and not isinstance(skeleton, str) and _body_names(skeleton))


def _skeleton(op: openapi.Operation) -> Any:
    """A body with every documented field (spec example first), to see which fields name objects."""
    from . import schema

    examples = openapi.request_examples(op)
    if examples:
        return next(iter(examples.values()))
    return schema.example(op.service, openapi.request_schema(op), full=True)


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
        probe: bool = False,
    ) -> PlannedCall:
        """probe=True plans a security probe: it is never sent with the operation's own valid token (call()
        refuses), so the EC-account and read-only-target rules do not apply; the run tag ownership still does."""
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
            raise GuardError(f"{op.key}: this operation needs a body.")
        if body is not None and not op.has_body:
            raise GuardError(f"{op.key}: this operation takes no body.")
        media = openapi.request_media(op) if body is not None else None
        if media == "text/plain" and not isinstance(body, str):
            raise GuardError(f"{op.key}: the body is plain text (text/plain); pass a string.")
        if media == "application/x-www-form-urlencoded" and not isinstance(body, dict):
            raise GuardError(f"{op.key}: the body is a form (application/x-www-form-urlencoded); pass an object.")

        notes = self._check_guards(op, kind, disruptive, path, body, probe)
        url = self.target.service_base_url(op.service) + _fill(op.path, path)
        return PlannedCall(op, kind, disruptive, url, query, body, tuple(notes), headers, media, probe)

    def _tenant_wide_allowed(self, op: openapi.Operation) -> str | None:
        """Why this tenant-wide or cache operation may be sent (None: never, the default). Only a test session of an EC
        account in qa2 allows the operations of catalog/generic-client.yaml ec_tenant_wide, with a snapshot first
        (user decision 2026-11-28, D2): rtpe_qa.tools.session.SessionClient."""
        return None

    def _check_guards(
        self, op: openapi.Operation, kind: str, disruptive: bool, path: Mapping[str, str], body: Any, probe: bool = False
    ) -> list[str]:
        forbidden = openapi.is_forbidden(op)
        allowed = self._tenant_wide_allowed(op) if not probe and (forbidden or tenant_wide(op)) else None
        if forbidden and not allowed:
            raise ProtectedDataError(
                f"{op.key} refused: bulk or tenant-wide operation (matches {forbidden!r}). Delete by name only what this run created."
            )
        if kind == "read":
            return []
        if self.target.tier != "safe":
            raise GuardError(f"{op.key} writes data: refused in a {self.target.tier} realm (only read operations through the generic client).")
        if self.target.suite == "health" and not probe:
            raise GuardError(f"{op.key} writes data: not allowed in a health (read-only) target.")
        if disruptive and self.target.suite != "heavy" and not probe:
            raise GuardError(
                f"{op.key} changes tenant-wide behavior (indexing, versions, configuration): it needs an EC account "
                "(qa2 only), i.e. a target resolved with suite 'heavy'."
            )
        if self.guard is None:
            raise GuardError(f"{op.key} writes data: it runs inside a recipe, with the run tag that run creates.")
        self.guard.check_reuse(f"{op.method} {op.key}")
        notes = [f"run tag {self.guard.run_tag}"]
        if allowed:
            return notes + [allowed]
        if kind == "delete" and not object_params(op):
            self.guard.check_bulk(f"{op.key} (DELETE without an object in the path)")
        if tenant_wide(op):
            self.guard.check_bulk(f"{op.key} (tenant-wide configuration, catalog/generic-client.yaml tenant_wide_paths)")
        self._check_ownership(op, path, body, probe)
        return notes

    def _check_ownership(self, op: openapi.Operation, path: Mapping[str, str], body: Any, probe: bool = False) -> None:
        assert self.guard is not None
        objects = object_params(op)
        if objects:
            first = objects[0]  # children (nodes, items, labels) inherit the ownership of the first object
            value = str(path[first])
            if _is_id_param(first):
                probe_id = probe and not self.guard.reused and value == probe_uuid(self.guard.run_tag)
                if value not in self.owned_ids and not self.guard.owns(value) and not probe_id:
                    if not _UUID.fullmatch(value):  # a name used as id (currency codes): say whose it is
                        self.guard.check_write(_kind_of(op), value, op=f"{op.method} {op.key}")
                    raise ProtectedDataError(
                        f"{op.key} refused: id {value!r} was not returned by a create call of this run. "
                        "Only ids this run's creates return (for objects named with its tag) can be written or deleted."
                    )
            else:
                self.guard.check_write(_kind_of(op), value, op=f"{op.method} {op.key}")
            for name in anchor_names(op, body):  # a rename or an update must keep the object inside the run
                self.guard.check_write(_kind_of(op), name, op=f"{op.method} {op.key} (new name)")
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
        if planned.probe and auth == "default":
            raise GuardError(f"{op.key}: a security probe is never sent with the operation's own valid token.")
        if planned.kind != "read":
            pause.check_write(self.target.realm, f"{op.method} {op.key}", suite=self.target.suite, probe=planned.probe)
        headers = dict(planned.headers)
        if auth == "default":
            headers["Authorization"] = f"Bearer {self.tokens.token(op.service)}"
        elif auth is not None:
            headers["Authorization"] = f"Bearer {auth}"
        send: dict[str, Any] = {}
        if planned.body is not None:
            if planned.media == "text/plain":
                headers["Content-Type"] = "text/plain"
                send["content"] = planned.body.encode("utf-8")
            elif planned.media == "application/x-www-form-urlencoded":
                send["data"] = planned.body
            elif planned.media and planned.media != "application/json":  # vendor JSON types
                headers["Content-Type"] = planned.media
                send["content"] = json.dumps(planned.body).encode("utf-8")
            else:
                send["json"] = planned.body
        response = self.http.request(op.method, planned.url, headers=headers, params=planned.query or None, **send)
        record = self.http.calls[-1]
        data = _parse(response.content)
        if planned.kind != "read" and 200 <= response.status_code < 300:
            self._track_ids(op, data)
        return ApiResult(
            response.status_code, record.elapsed_ms, redact_body(response.content, max_chars), data, dict(response.headers),
            len(response.content or b""),
        )

    def _track_ids(self, op: openapi.Operation, data: Any) -> None:
        """Ids become owned only when a create call of this run returns them for the object it created: one object
        (never a list) whose own name carries this run's tag. Ids echoed by other writes (an existing dataset dimID,
        a linked table) never become owned."""
        if self.guard is None or not is_create(op) or not isinstance(data, dict):
            return
        own_names = [v for k, v in data.items() if isinstance(v, str) and _is_name_key(k)]
        if not any(self.guard.owns(name) for name in own_names):
            return
        for key in ("id", "dimID", "tableId", "methodId"):
            if isinstance(data.get(key), str):
                self.owned_ids.add(data[key])


_BARE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
_CREATE = re.compile(r"(?i)^(create|add)")


def is_create(op: openapi.Operation) -> bool:
    """A call that creates a new object (createX, add, CreateUom...): the only source of owned ids."""
    return op.method in ("POST", "PUT") and openapi.classify(op) == "write" and bool(_CREATE.match(op.operation_id))


def _parse(content: bytes) -> Any:
    """Parsed JSON body; a bare identifier (some endpoints answer a raw id with a JSON content type) as a string."""
    if not content:
        return None
    try:
        return json.loads(content)
    except ValueError:
        text = content.decode("utf-8", "replace").strip()
        return text if _BARE_ID.fullmatch(text) else None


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
