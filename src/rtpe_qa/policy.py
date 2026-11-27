"""Which operations the agent never sends, and why. Used by the matrix (shown as "excluded by rule", not as gaps),
the sweep, the security probes, the lifecycle recipe generator and the planner.

- forbidden: bulk or tenant-wide deletes (catalog/generic-client.yaml forbidden_operation_patterns).
- not served: documented in the spec but not served by the service (catalog/verified-behavior.yaml `not_served`;
  that file wins over the specs).
- tenant-wide: writes that change configuration for the whole tenant (tenant_wide_paths), or whose target cannot be
  tied to objects of the run (no object in the path and no name in the body): the guards could not keep them inside
  the run's own data.
"""

from __future__ import annotations

import re
from functools import lru_cache

from . import catalog, openapi

CATEGORIES = ("forbidden", "not served", "tenant-wide")


@lru_cache(maxsize=None)
def _not_served() -> tuple[tuple[str, str, str], ...]:
    out = []
    for entry in catalog.load("verified-behavior") or []:
        for rule in entry.get("not_served") or []:
            out.append((rule["service"], rule["path"], entry["id"]))
    return tuple(out)


def not_served(op: openapi.Operation) -> str | None:
    """Id of the verified-behavior entry that says the route is not served, or None."""
    for service, pattern, entry_id in _not_served():
        if service == op.service and re.search(pattern, op.path):
            return entry_id
    return None


@lru_cache(maxsize=None)
def _public() -> tuple[tuple[str, str, str, str], ...]:
    out = []
    for entry in catalog.load("verified-behavior") or []:
        for rule in entry.get("public") or []:
            out.append((rule["service"], rule["method"].upper(), rule["path"], entry["id"]))
    return tuple(out)


def public(op: openapi.Operation) -> str | None:
    """Id of the verified-behavior entry that says the route answers without a token by design (liveness), or None.
    A missing `security` in a spec does not make a route public: conversion deleteCurrency has none and asks for auth."""
    for service, method, pattern, entry_id in _public():
        if service == op.service and method == op.method and re.search(pattern, op.path):
            return entry_id
    return None


def exclusion(op: openapi.Operation) -> tuple[str, str] | None:
    """(category, reason) when the agent never sends this operation, else None."""
    from . import generic

    pattern = openapi.is_forbidden(op)
    if pattern:
        return "forbidden", f"bulk or tenant-wide delete (matches {pattern!r} in catalog/generic-client.yaml)"
    entry = not_served(op)
    if entry:
        return "not served", f"documented but not served by {op.service} (catalog/verified-behavior.yaml {entry})"
    if openapi.classify(op) != "read":
        if generic.tenant_wide(op):
            return "tenant-wide", "changes configuration for the whole tenant (catalog/generic-client.yaml tenant_wide_paths)"
        if not generic.ownable(op):
            return "tenant-wide", "cannot be tied to run-tagged objects (no object in the path and no name in the body)"
    return None


@lru_cache(maxsize=None)
def excluded() -> dict[str, tuple[str, str]]:
    """operation key -> (category, reason) for every excluded operation of specs/."""
    return {op.key: why for op in openapi.load_operations() if (why := exclusion(op))}
