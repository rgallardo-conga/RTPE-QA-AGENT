"""Index of every operation of the six OpenAPI specs in specs/ (the routes' source of truth).

Specs are a guide: catalog/verified-behavior.yaml wins when they disagree. Two spec quirks are normalized
here so that URLs match what the services really serve: prontoui and uom list some paths with a leading
/api although the server url already ends in /api.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from . import catalog

METHODS = ("get", "post", "put", "patch", "delete", "head")
_PARAM_RE = re.compile(r"\{([^}]+)\}")
# springdoc documents the injected security principal as a request body; it is not one
_PSEUDO_BODY_REFS = ("/AuthenticatedPrincipal",)


@dataclass(frozen=True)
class Param:
    name: str
    where: str  # path | query | header
    required: bool
    type: str
    format: str = ""  # e.g. uuid: the services match such routes only for well-formed values


@dataclass(frozen=True)
class Operation:
    service: str
    operation_id: str
    method: str  # upper case
    path: str  # normalized, relative to <service base>/api
    spec_path: str  # as written in the spec
    summary: str
    tags: tuple[str, ...]
    params: tuple[Param, ...]
    has_body: bool
    body_required: bool
    deprecated: bool = False

    @property
    def key(self) -> str:
        return f"{self.service}.{self.operation_id}"

    @property
    def path_params(self) -> tuple[str, ...]:
        return tuple(_PARAM_RE.findall(self.path))

    def path_regex(self) -> re.Pattern[str]:
        parts = _PARAM_RE.split(self.path)
        out = []
        for i, part in enumerate(parts):
            out.append(re.escape(part) if i % 2 == 0 else "[^/]+")
        return re.compile("".join(out))


def specs_dir() -> Path:
    return catalog.root() / "specs"


def _resolve(spec: dict[str, Any], node: Any) -> Any:
    seen = 0
    while isinstance(node, dict) and "$ref" in node and seen < 10:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            return {}
        cur: Any = spec
        for part in ref[2:].split("/"):
            cur = cur.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(cur, dict) else {}
        node = cur
        seen += 1
    return node


def normalize_path(path: str, server_url: str | None) -> str:
    if (server_url or "").rstrip("/").endswith("/api") and path.startswith("/api/"):
        return path[len("/api"):]
    return path


def _params(spec: dict[str, Any], path_item: dict[str, Any], op: dict[str, Any]) -> tuple[Param, ...]:
    merged: dict[tuple[str, str], Param] = {}
    for raw in list(path_item.get("parameters", [])) + list(op.get("parameters", [])):
        p = _resolve(spec, raw)
        if not isinstance(p, dict) or "name" not in p:
            continue
        schema = _resolve(spec, p.get("schema") or {})
        merged[(p["in"], p["name"])] = Param(
            name=p["name"],
            where=p["in"],
            required=bool(p.get("required")) or p["in"] == "path",
            type=str((schema or {}).get("type", "string")),
            format=str((schema or {}).get("format", "")),
        )
    return tuple(merged.values())


def _real_body(body: dict[str, Any]) -> bool:
    """False for request bodies that are spec artifacts: the security principal, or `*/*` without a schema."""
    content = body.get("content") or {}
    if not content:
        return bool(body)
    for media, value in content.items():
        schema = (value or {}).get("schema") or {}
        ref = schema.get("$ref", "") if isinstance(schema, dict) else ""
        if any(ref.endswith(p) for p in _PSEUDO_BODY_REFS):
            continue
        if media == "*/*" and not schema:
            continue
        return True
    return False


def parse_spec(service: str, spec: dict[str, Any]) -> list[Operation]:
    server = (spec.get("servers") or [{}])[0].get("url")
    ops: list[Operation] = []
    for spec_path, item in (spec.get("paths") or {}).items():
        for method in METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            body = _resolve(spec, op.get("requestBody") or {})
            real = _real_body(body) if isinstance(body, dict) else False
            ops.append(
                Operation(
                    service=service,
                    operation_id=op.get("operationId") or f"{method}{spec_path}",
                    method=method.upper(),
                    path=normalize_path(spec_path, server),
                    spec_path=spec_path,
                    summary=(op.get("summary") or "").strip(),
                    tags=tuple(op.get("tags") or ()),
                    params=_params(spec, item, op),
                    has_body=real,
                    body_required=bool(body.get("required")) and real if body else False,
                    deprecated=bool(op.get("deprecated")),
                )
            )
    return ops


@lru_cache(maxsize=None)
def load_operations() -> tuple[Operation, ...]:
    ops: list[Operation] = []
    for service in catalog.load("generic-client")["services"]:
        ops.extend(parse_spec(service, spec_of(service)))
    seen: dict[str, Operation] = {}
    for op in ops:
        if op.key in seen:
            raise ValueError(f"Duplicate operation {op.key}: {seen[op.key].path} and {op.path}")
        seen[op.key] = op
    return tuple(ops)


def find(service: str, operation_id: str) -> Operation:
    for op in load_operations():
        if op.service == service and op.operation_id == operation_id:
            return op
    close = sorted(o.operation_id for o in load_operations() if o.service == service and operation_id.lower() in o.operation_id.lower())[:8]
    hint = f" Similar: {', '.join(close)}." if close else ""
    raise KeyError(f"No operation {operation_id!r} in service {service!r}.{hint}")


def classify(op: Operation) -> str:
    """read | write | delete."""
    if op.method in ("GET", "HEAD"):
        return "read"
    if op.method == "DELETE":
        return "delete"
    if op.method == "POST":
        for pattern in catalog.load("generic-client")["read_posts"].get(op.service, []):
            if re.fullmatch(pattern, op.operation_id):
                return "read"
    return "write"


def is_disruptive(op: Operation) -> bool:
    if classify(op) == "read":
        return False
    return any(re.search(p, op.path) for p in catalog.load("generic-client")["disruptive_paths"])


def is_forbidden(op: Operation) -> str | None:
    if op.method in ("GET", "HEAD"):
        return None
    for pattern in catalog.load("generic-client")["forbidden_operation_patterns"]:
        if re.search(pattern, f"{op.operation_id} {op.path}"):
            return pattern
    return None


@lru_cache(maxsize=None)
def spec_of(service: str) -> dict[str, Any]:
    """The parsed spec. Parsing the six specs (about 2.8 MB of YAML) took about 3.6 s per process with the pure-Python
    loader: libyaml (CSafeLoader) when available, and a pickle cache under .tmp/spec-cache keyed by the spec's SHA-256
    (a changed spec gets a new key; the cache is the repo's own scratch, rule 8)."""
    import hashlib
    import pickle

    path = specs_dir() / f"openapi-{service}-service.yaml"
    raw = path.read_bytes()
    cache = catalog.root() / ".tmp" / "spec-cache" / f"{service}-{hashlib.sha256(raw).hexdigest()[:20]}.pickle"
    if cache.is_file():
        try:
            with cache.open("rb") as handle:
                return pickle.load(handle)
        except (OSError, pickle.PickleError, EOFError):
            pass
    data = yaml.load(raw, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp")
        with tmp.open("wb") as handle:
            pickle.dump(data, handle, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(cache)
    except OSError:
        pass
    return data


def raw_operation(op: Operation) -> dict[str, Any]:
    return spec_of(op.service)["paths"][op.spec_path][op.method.lower()]


def resolve(service: str, node: Any) -> Any:
    return _resolve(spec_of(service), node)


def request_schema(op: Operation) -> dict[str, Any] | None:
    if not op.has_body:
        return None
    body = resolve(op.service, raw_operation(op).get("requestBody") or {})
    for media, content in (body.get("content") or {}).items():
        if "json" in media or media == "*/*":
            return content.get("schema")
    return None


def media_override(op: Operation) -> str | None:
    """Content type catalog/verified-behavior.yaml `media` says the service really accepts (it wins over the spec)."""
    for entry in catalog.load("verified-behavior") or []:
        for rule in entry.get("media") or []:
            if rule["service"] == op.service and re.search(rule["op"], op.operation_id):
                return str(rule["send"])
    return None


def request_media(op: Operation) -> str | None:
    """Content type to send: a verified override, then JSON (vendor JSON types kept as is), then text/plain, then
    form; `*/*` -> JSON."""
    if not op.has_body:
        return None
    override = media_override(op)
    if override:
        return override
    media = [m.split(";", 1)[0].strip() for m in (resolve(op.service, raw_operation(op).get("requestBody") or {}).get("content") or {})]
    for test in (lambda m: m == "application/json", lambda m: "json" in m, lambda m: m == "text/plain",
                 lambda m: m == "application/x-www-form-urlencoded"):
        for m in media:
            if test(m):
                return m
    return "application/json"


def request_examples(op: Operation) -> dict[str, Any]:
    """Request examples of the spec (name -> value), the ones documented as errors excluded."""
    out: dict[str, Any] = {}
    body = resolve(op.service, raw_operation(op).get("requestBody") or {})
    for content in (body.get("content") or {}).values():
        for name, example in (content.get("examples") or {}).items():
            example = resolve(op.service, example)
            if isinstance(example, dict) and "value" in example and not name.upper().startswith("ERROR"):
                out[name] = example["value"]
    return out


def response_schemas(op: Operation) -> dict[str, dict[str, Any] | None]:
    """status code (str) -> JSON schema (unresolved) or None when the response has no JSON body."""
    out: dict[str, dict[str, Any] | None] = {}
    for status, raw in (raw_operation(op).get("responses") or {}).items():
        resp = resolve(op.service, raw)
        schema = None
        for media, content in (resp.get("content") or {}).items():
            if "json" in media or media == "*/*":
                schema = content.get("schema")
                break
        out[str(status)] = schema
    return out


def success_statuses(op: Operation) -> tuple[int, ...]:
    codes = [int(s) for s in response_schemas(op) if s.isdigit() and 200 <= int(s) < 300]
    return tuple(codes) or (200, 201, 202, 204)


def match_concrete(service: str, method: str, concrete_path: str) -> Operation | None:
    """Operation of `service` whose route template matches a concrete path ('/dimensions/name/DIM1/nodes')."""
    path = concrete_path.split("?", 1)[0].rstrip("/") or "/"
    best: Operation | None = None
    for op in load_operations():
        if op.service != service or op.method != method.upper():
            continue
        if op.path_regex().fullmatch(path):
            # prefer the template with the most literal characters (fewest wildcards)
            if best is None or len(_PARAM_RE.sub("", op.path)) > len(_PARAM_RE.sub("", best.path)):
                best = op
    return best
