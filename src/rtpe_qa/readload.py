"""Read load for every eligible read endpoint (catalog/load-reads.yaml).

One workload per service and dataset, `reads-<service>-<dataset>`:
- dataset: every eligible GET the dataset parameterizes (the sweep's values plus the model's load values) and the
  read-only POSTs with the model's bodies; answers catalog/sweep.yaml `expect` documents are accepted;
- negative: endpoints whose only answer on the dataset tenants is an error, with that expected status;
- owned: endpoints only a small run-tagged fixture parameterizes. rtpe_qa.load creates it before the load and deletes
  it after it (recipe runner: DataGuard, cleanups in reverse order), never under load.
Known failures of the tenant and services the account may not call are never sent. Nothing here sends anything:
requests are only planned through the generic client's guards (every one must be a read).
"""

from __future__ import annotations

import copy
import json
import random
import re
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Iterator
from urllib.parse import urlencode

from . import catalog, openapi, policy
from .generic import GenericClient, PlannedCall
from .sweep import Resolver, Unresolved, known_issue
from .target import GuardError, Target

PREFIX = "reads-"
_VAR = re.compile(r"\$\{([^}]+)\}")
_WHOLE = re.compile(r"^\$\{([^}]+)\}$")
OK_2XX = ((200, 299),)
STATIC_TAG = "QA000000000000STAT"  # placeholder run tag for static analysis (never sent)


def model() -> dict[str, Any]:
    return catalog.load("load-reads")


def services_of(dataset: str) -> list[str]:
    """The services a dataset's workloads cover (`services` of the dataset entry, default: every service)."""
    m = model()
    return list((m["datasets"].get(dataset) or {}).get("services") or m["services"])


def names() -> list[str]:
    m = model()
    return [workload_name(service, dataset) for service in m["services"] for dataset in m["datasets"]
            if service in services_of(dataset)]


def workload_name(service: str, dataset: str) -> str:
    return f"{PREFIX}{service}-{dataset}"


def is_generated(name: str | None) -> bool:
    return bool(name) and str(name).startswith(PREFIX)


def parse(name: str) -> tuple[str, str]:
    m = model()
    if is_generated(name):
        rest = name[len(PREFIX):]
        for dataset in m["datasets"]:
            service = rest[: -len(dataset) - 1]
            if rest.endswith(f"-{dataset}") and service in services_of(dataset):
                return service, dataset
    raise GuardError(f"Unknown read workload {name!r}. Known: {', '.join(names())}.")


def holds(account: Any, dataset: str) -> bool:
    """The account may run the dataset's workloads: it holds the cataloged dataset, or the entry names it (`accounts`:
    the EC tenant's values-free lists, which need no cataloged data)."""
    return dataset in account.datasets or account.name in ((model()["datasets"].get(dataset) or {}).get("accounts") or [])


def values_free(dataset: str) -> bool:
    return bool((model()["datasets"].get(dataset) or {}).get("values_free"))


def dataset_for_account(account: Any, service: str | None = None) -> str | None:
    """The first dataset of the model the account holds (dataset1 for control-developers, companyp-default for company-p,
    ec-lists for the EC accounts) that covers the service: ec-own for the EC accounts' services their lists cannot
    parameterize."""
    return next((d for d in model()["datasets"] if holds(account, d) and (service is None or service in services_of(d))),
                None)


def suite_of(dataset: str) -> str:
    return model()["datasets"][dataset].get("suite", "load")


def eligible_reads(service: str) -> list[openapi.Operation]:
    return [o for o in openapi.load_operations()
            if o.service == service and openapi.classify(o) == "read" and not policy.exclusion(o)]


def metric_name(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", key)[:100]


# ----------------------------------------------------------------------------- endpoints


@dataclass
class Endpoint:
    """One endpoint of a workload: its request variants (planned through the guards) and the answers it accepts."""

    key: str
    source: str  # dataset | negative | owned | workload
    variants: list[PlannedCall]
    accept: tuple[Any, ...] = OK_2XX  # statuses (int) or ranges (lo, hi)
    why: str = ""

    @property
    def service(self) -> str:
        return self.key.split(".", 1)[0]

    @property
    def op(self) -> str:
        return self.key.split(".", 1)[1]

    @property
    def method(self) -> str:
        return self.variants[0].operation.method

    def accepts(self, status: int | None) -> bool:
        if status is None:
            return False
        return any(status == a if isinstance(a, int) else a[0] <= status <= a[1] for a in self.accept)

    def accept_text(self) -> str:
        return ", ".join(str(a) if isinstance(a, int) else f"{a[0] // 100}xx" for a in self.accept)

    def to_k6(self) -> dict[str, Any]:
        return {"key": self.key, "service": self.service, "op": self.op, "method": self.method, "source": self.source,
                "metric": metric_name(self.key), "accept": [a if isinstance(a, int) else list(a) for a in self.accept],
                "variants": [k6_variant(p) for p in self.variants]}


def k6_variant(planned: PlannedCall) -> dict[str, Any]:
    """URL (with the query), body and headers as k6 sends them. No Authorization header: k6 adds the token from the
    OS environment."""
    url = planned.url + (("?" + urlencode(planned.query)) if planned.query else "")
    headers = dict(planned.headers)
    body = None
    if planned.body is not None:
        if planned.media == "text/plain":
            body, headers["Content-Type"] = str(planned.body), "text/plain"
        elif planned.media == "application/x-www-form-urlencoded":  # as the agent's client sends it (lists: repeated keys)
            body, headers["Content-Type"] = urlencode(planned.body, doseq=True), planned.media
        else:
            body, headers["Content-Type"] = json.dumps(planned.body, separators=(",", ":")), planned.media or "application/json"
    return {"url": url, "body": body, "headers": headers}


# ----------------------------------------------------------------------------- values


class Values:
    """Values of a dataset's requests, in order: the entry's own values (negative endpoints), per-operation overrides,
    rotations across variants, the dataset's load values, ${tag}, then the sweep's values (static and discovered)."""

    def __init__(self, dataset: str, resolver: Resolver, tag: str, rnd: random.Random | None = None):
        self.dataset = dataset
        self.spec = model()["datasets"][dataset]
        self.resolver = resolver
        self.tag = tag
        self.rnd = rnd or random.Random(1)

    def get(self, name: str, op: openapi.Operation, variant: int = 0, entry: dict[str, Any] | None = None) -> Any:
        if name == "batch":
            return self.batch(op, variant)
        sources = [(entry or {}).get("values") or {}]
        sources += [v for pattern, v in (self.spec.get("op_values") or {}).items() if re.fullmatch(pattern, op.key)]
        for source in sources:
            if name in source:
                return self.render(source[name], op, variant, entry)
        rotate = (self.spec.get("rotate") or {}).get(name)
        if rotate:
            return rotate[variant % len(rotate)]
        values = self.spec.get("values") or {}
        if name in values:
            return self.render(values[name], op, variant, entry)
        if name == "tag":
            return self.tag
        return self.resolver.value(name, op)

    def render(self, value: Any, op: openapi.Operation, variant: int = 0, entry: dict[str, Any] | None = None) -> Any:
        if isinstance(value, str):
            whole = _WHOLE.fullmatch(value)
            if whole:
                return self.get(whole.group(1), op, variant, entry)
            return _VAR.sub(lambda m: str(self.get(m.group(1), op, variant, entry)), value)
        if isinstance(value, list):
            return [self.render(v, op, variant, entry) for v in value]
        if isinstance(value, dict):
            return {k: self.render(v, op, variant, entry) for k, v in value.items()}
        return value

    def batch(self, op: openapi.Operation, variant: int) -> Any:
        spec = self.spec.get("batch") or {}
        if spec.get("generator") == "dataset1_random_nodes":
            items = []
            for _ in range(int(spec.get("size", 10))):
                node = self.rnd.randint(1, 1_000_000)
                items.append({"key": [{"dimName": f"DIM{d}", "nodeName": node} for d in range(1, 6)]})
            return {"batchItems": items}
        if "body" in spec:
            return self.render(copy.deepcopy(spec["body"]), op, variant)
        raise Unresolved(f"no batch for {self.dataset} (catalog/load-reads.yaml)")

    def variants_for(self, op: openapi.Operation, template: Any) -> int:
        """Generated batches and rotated path values vary per request variant; everything else is one request."""
        text = json.dumps(template) if template is not None else ""
        if "${batch}" in text:
            return max(1, int(self.spec.get("variants", 1)))
        rotated = [k for k in (self.spec.get("rotate") or {}) if k in op.path_params]
        return max([len(self.spec["rotate"][k]) for k in rotated] or [1])


def _post_template(posts: dict[str, Any], op: openapi.Operation) -> Any:
    for pattern, spec in (posts or {}).items():
        if re.search(pattern, op.operation_id):
            return copy.deepcopy(spec.get("body"))
    return None


def _expected_by_dataset() -> dict[tuple[str, str], tuple[int, ...]]:
    out: dict[tuple[str, str], set[int]] = {}
    for e in catalog.load("sweep").get("expect") or []:
        out.setdefault((e["service"], e["op"]), set()).add(int(e["status"]))
    return {k: tuple(sorted(v)) for k, v in out.items()}


def _sweep_skips() -> dict[tuple[str, str], str]:
    return {(s["service"], s["op"]): s["reason"] for s in catalog.load("sweep").get("skip") or []}


def _requests(service: str, dataset: str, values: Values) -> Iterator[tuple]:
    """For every eligible read of the service: ("ok", op, source, accept, why, [(path, query, body) per variant]) or
    ("excluded", op, reason). Shared by the live builder and the static analysis (coverage). A values-free dataset
    (the EC tenant's lists) keeps only the reads that take no value at all, accepted only with a 2xx."""
    m = model()
    negative = m.get("negative") or {}
    posts = (m.get("posts") or {}).get(service) or {}
    expects = _expected_by_dataset()
    skips = _sweep_skips()
    overrides = values.spec.get("op_values") or {}
    free = bool(values.spec.get("values_free"))
    for op in eligible_reads(service):
        if free and (op.path_params or op.has_body or any(p.where == "query" and p.required for p in op.params)):
            yield ("excluded", op, f"takes values: {dataset} holds no cataloged data, only the reads without values")
            continue
        entry = None if free else negative.get(op.key)
        template = None
        if op.has_body:
            template = copy.deepcopy(entry["body"]) if entry and "body" in entry else _post_template(posts, op)
            if template is None:
                yield ("excluded", op, "read-only POST without a body in catalog/load-reads.yaml posts")
                continue
        elif (service, op.operation_id) in skips and not any(re.fullmatch(p, op.key) for p in overrides):
            yield ("excluded", op, f"catalog/sweep.yaml skip: {skips[(service, op.operation_id)]}")
            continue
        try:
            requests = []
            for i in range(values.variants_for(op, template)):
                path = {p: str(values.get(p, op, i, entry)) for p in op.path_params}
                query = {p.name: str(values.get(p.name, op, i, entry)) for p in op.params if p.where == "query" and p.required}
                body = values.render(template, op, i, entry) if template is not None else None
                requests.append((path, query, body))
        except Unresolved as exc:
            yield ("excluded", op, f"not parameterized by {dataset}: {exc}")
            continue
        if entry:
            yield ("ok", op, "negative", tuple(entry["expect"]), entry.get("why", ""), requests)
        else:
            accept = OK_2XX + (() if free else expects.get((service, op.operation_id), ()))
            why = "documented answer of the dataset tenant accepted (catalog/sweep.yaml expect)" if len(accept) > 1 else ""
            yield ("ok", op, "dataset", accept, why, requests)


def dataset_endpoints(client: GenericClient, service: str, dataset: str, resolver: Resolver,
                      *, seed: int = 1) -> tuple[list[Endpoint], list[tuple[str, str]]]:
    """The dataset and negative endpoints of a workload, planned through the guards, and the excluded ones (reason)."""
    gap = client.target.service_account.denied_reason(service)
    if gap:
        raise GuardError(f"account gap: {client.target.service_account.name} may not call {service} in "
                         f"{client.target.realm} ({gap}).")
    tag = client.guard.run_tag if client.guard else STATIC_TAG
    values = Values(dataset, resolver, tag, random.Random(seed))
    endpoints: list[Endpoint] = []
    excluded: list[tuple[str, str]] = []
    for item in _requests(service, dataset, values):
        if item[0] == "excluded":
            excluded.append((item[1].key, item[2]))
            continue
        _, op, source, accept, why, requests = item
        variants = []
        try:
            for path, query, body in requests:
                planned = client.plan(service, op.operation_id, path=path, query=query, body=body)
                if planned.kind != "read":
                    raise GuardError(f"{op.key} is not a read")
                variants.append(planned)
        except GuardError as exc:
            excluded.append((op.key, f"refused by the guards: {exc}"))
            continue
        concrete = variants[0].url.split("/api", 1)[1] if "/api" in variants[0].url else variants[0].url
        issue = known_issue(client.target, service, concrete)
        if issue:
            excluded.append((op.key, f"known failure {issue} for this tenant (catalog/verified-behavior.yaml): not sent"))
            continue
        endpoints.append(Endpoint(op.key, source, variants, accept, why))
    return endpoints, excluded


# ----------------------------------------------------------------------------- owned fixtures


def owned_spec(service: str, account: str) -> dict[str, Any] | None:
    """The run-owned fixture for the service's reads, or None (none, or an account gap). `accounts` narrows it for an
    account: a smaller scope and the setup steps that account must skip (e.g. a create it cannot do)."""
    spec = (model().get("owned") or {}).get(service)
    if not spec or account in (spec.get("account_gap") or []):
        return None
    narrow = (spec.get("accounts") or {}).get(account)
    if not narrow:
        return spec
    out = copy.deepcopy(spec)
    out["scope"] = narrow.get("scope", spec["scope"])
    skip = set(narrow.get("skip_steps") or [])
    out["setup"] = [s for s in out.get("setup") or [] if s.get("id") not in skip]
    return out


def own_data(dataset: str) -> dict[str, Any] | None:
    """The dataset's own run-owned mini dataset (`owned: <section>` of the dataset entry, e.g. ec_own for the EC
    accounts), or None."""
    name = (model()["datasets"].get(dataset) or {}).get("owned")
    return model().get(name) if name else None


def _applies(entry: dict[str, Any], service: str, account: str) -> bool:
    """An entry of `load_steps` or `by_op` that names `services` and `accounts` applies only to them."""
    return (not entry.get("services") or service in entry["services"]) and            (not entry.get("accounts") or account in entry["accounts"])


def own_spec(service: str, own: dict[str, Any], account: str = "") -> dict[str, Any]:
    """The owned spec of one service over a whole-dataset fixture: every read it can bind (scope: all). Like a dataset,
    its reads accept the documented answers of an unconfigured tenant or object (catalog/sweep.yaml expect).

    Two additions serve the load only (the contract sweep reads `steps` as they are):
    - `load_steps`: setup steps of this service and account (e.g. the own currency pair, only for the accounts whose
      currency deletes work, the uom category, only where its create works), appended after `steps`;
    - `by_op`: reads that need their own path values, body or expected answers (`bind`, `body`, `expect`, `why`), for the
      service and account (a read of an object the account's fixture does not hold is not sent for it)."""
    extra = [{k: v for k, v in step.items() if k not in ("services", "accounts")}
             for step in own.get("load_steps") or [] if _applies(step, service, account)]
    by_op = {key: {k: v for k, v in entry.items() if k not in ("services", "accounts")}
             for key, entry in (own.get("by_op") or {}).items()
             if key.split(".", 1)[0] == service and _applies(entry, service, account)}
    return {"fixture_steps": (own.get("steps") or []) + extra,
            "vars": {**(own.get("vars") or {}), **((own.get("vars_by_service") or {}).get(service) or {})},
            "setup": [], "scope": ".",
            "bind": {**(own.get("bind") or {}), **((own.get("bind_by_service") or {}).get(service) or {})},
            "posts": (own.get("posts") or {}).get(service) or {}, "by_op": by_op, "documented": True}


def owned_for(service: str, account: str, dataset: str) -> dict[str, Any] | None:
    """The fixture a workload of this dataset uses with this account: the dataset's own mini dataset where it has one
    (ec-own), none for another values-free dataset, else the service's owned fixture."""
    own = own_data(dataset)
    if own is not None:
        return own_spec(service, own, account)
    return None if values_free(dataset) else owned_spec(service, account)


def owned_ops(service: str, spec: dict[str, Any]) -> list[openapi.Operation]:
    scope = re.compile(spec["scope"])
    bind = spec.get("bind") or {}
    out = []
    by_op = spec.get("by_op") or {}
    for op in eligible_reads(service):
        if op.key in by_op:  # its own values, body and expected answers
            out.append(op)
            continue
        if not scope.search(op.path) or any(p not in bind for p in op.path_params):
            continue
        if any(p.where == "query" and p.required and p.name not in bind for p in op.params):
            continue
        if op.has_body and _post_template(spec.get("posts") or {}, op) is None:
            continue
        out.append(op)
    return out


def fixture_recipe(service: str, account: str, workload: str) -> dict[str, Any] | None:
    """Recipe of the fixture (fixture of catalog/lifecycles.yaml plus the setup steps, all critical), or None."""
    from . import lifecycle

    _, dataset = parse(workload) if is_generated(workload) else (service, "")
    spec = owned_for(service, account, dataset) if dataset else owned_spec(service, account)
    if spec is None:
        return None
    fx_vars: dict[str, Any] = {}
    fx_steps: list[dict[str, Any]] = copy.deepcopy(spec.get("fixture_steps") or [])
    if spec.get("fixture"):
        fixture = lifecycle.model()["fixtures"][spec["fixture"]]
        fx_vars, fx_steps = dict(fixture.get("vars") or {}), copy.deepcopy(fixture.get("steps") or [])
    steps = [{**s, "critical": True} for s in fx_steps + copy.deepcopy(spec.get("setup") or [])]
    return {"name": f"loadfix-{workload}", "suite": "functional", "writes": True, "keep_going": False, "contract": False,
            "description": f"run-owned fixture of the read load {workload}: created before the load, deleted after it",
            "vars": {**fx_vars, **(spec.get("vars") or {})}, "steps": steps}


def owned_endpoints(client: GenericClient, service: str, spec: dict[str, Any], render: Callable[[Any], Any]) -> list[Endpoint]:
    """Endpoints of the fixture's objects. render: the fixture run's templating (its captures and variables)."""
    out = []
    expects = _expected_by_dataset() if spec.get("documented") else {}
    for op in owned_ops(service, spec):
        entry = (spec.get("by_op") or {}).get(op.key) or {}
        bind = {**(spec.get("bind") or {}), **(entry.get("bind") or {})}
        path = {p: str(render(bind[p])) for p in op.path_params}
        query = {p.name: str(render(bind[p.name])) for p in op.params if p.where == "query" and p.required}
        template = (copy.deepcopy(entry["body"]) if "body" in entry else _post_template(spec.get("posts") or {}, op))             if op.has_body else None
        body = render(template) if template is not None else None
        planned = client.plan(service, op.operation_id, path=path, query=query, body=body)
        if planned.kind != "read":
            raise GuardError(f"{op.key} is not a read")
        if entry.get("expect"):  # a read measured on its documented error answer, as the dataset tenants' negative reads
            out.append(Endpoint(op.key, "negative", [planned], tuple(int(x) for x in entry["expect"]), entry.get("why", "")))
            continue
        accept = OK_2XX + expects.get((service, op.operation_id), ())
        why = f"run-owned fixture ({spec.get('fixture') or 'setup steps'})" + (
            "; documented answer accepted (catalog/sweep.yaml expect)" if len(accept) > len(OK_2XX) else "")
        out.append(Endpoint(op.key, "owned", [planned], accept, why))
    return out


# ----------------------------------------------------------------------------- static analysis (coverage)


def _dataset_tenant(dataset: str) -> str | None:
    own = (model()["datasets"].get(dataset) or {}).get("tenant_id")  # values-free datasets name their tenant
    if own:
        return own
    data = catalog.load("datasets")
    tenant = ((data.get("datasets") or {}).get(dataset) or {}).get("tenant")
    return ((data.get("tenants") or {}).get(tenant) or {}).get("tenant_id")


def _known_paths(tenant_id: str | None) -> set[tuple[str, str]]:
    out = set()
    for entry in catalog.load("verified-behavior"):
        for kf in entry.get("known_failures") or []:
            if kf.get("tenant") in (None, tenant_id):
                out.add((kf.get("service"), kf.get("path")))
    return out


def default_account(dataset: str) -> str | None:
    """The account a dataset's load runs resolve to by default (control-developers for dataset1; the first named
    account for a dataset that names its accounts)."""
    from .target import load_service_accounts

    named = (model()["datasets"].get(dataset) or {}).get("accounts") or []
    if named:
        return named[0]
    accounts = catalog.load("service-accounts")
    default = (accounts.get("selection") or {}).get("default_in_safe_realms")
    holders = [a.name for a in load_service_accounts().values() if dataset in a.datasets]
    return default if default in holders else (holders[0] if holders else None)


def static_endpoints(name: str) -> dict[str, list[tuple[str, str]]]:
    """{source: [(operation key, note)]} and "excluded" for a workload, without a realm or any request. Discovered
    values count as available (they are read before the load)."""
    service, dataset = parse(name)
    stub = SimpleNamespace(service_account=SimpleNamespace(datasets=(dataset,), name=dataset))
    values = Values(dataset, Resolver(stub), STATIC_TAG)  # type: ignore[arg-type]
    known = _known_paths(_dataset_tenant(dataset))
    out: dict[str, list[tuple[str, str]]] = {"dataset": [], "negative": [], "owned": [], "excluded": []}
    owned_keys: set[str] = set()
    spec = owned_for(service, default_account(dataset) or "", dataset)
    if spec:
        # a dataset that names several accounts (the EC pool) may serve a read only to one of them (the own uom category of
        # rtpe-ec3, the own currency pair of rtpe-ec and rtpe-ec2): count what any of them reads
        accounts = (model()["datasets"].get(dataset) or {}).get("accounts") or [default_account(dataset) or ""]
        for account in accounts:
            other = owned_for(service, account, dataset)
            if other:
                owned_keys |= {op.key for op in owned_ops(service, other)}
        out["owned"] = [(k, f"run-owned fixture ({spec.get('fixture') or 'setup steps'})") for k in sorted(owned_keys)]
    for item in _requests(service, dataset, values):
        op = item[1]
        if op.key in owned_keys:
            continue
        if item[0] == "excluded":
            out["excluded"].append((op.key, item[2]))
        elif not op.path_params and (service, op.path) in known:
            out["excluded"].append((op.key, "known failure of the dataset tenant: not sent"))
        else:
            out[item[2]].append((op.key, item[4]))
    return out


def static_ops(name: str) -> frozenset[str]:
    found = static_endpoints(name)
    return frozenset(k for source in ("dataset", "negative", "owned") for k, _ in found[source])
