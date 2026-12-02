"""Helpers shared by the tool implementations."""

from __future__ import annotations

from typing import Any, Iterable

from .core import Outcome, Param, ToolContext, ToolError, ToolFailure

HIGHEST = {"pros-dimension-consistency": "HIGHEST"}
LOCALE = Param("locale", "string", "label locale", "en")


def labels(value: str, locale: str = "en") -> list[dict[str, str]]:
    return [{"locale": locale, "value": value}]


def chunks(items: list[Any], size: int) -> Iterable[list[Any]]:
    for i in range(0, len(items), max(1, size)):
        yield items[i:i + size]


def must(ctx: ToolContext, out: Outcome, what: str) -> Outcome:
    """Stop the tool when a live call did not answer as expected (a dry run always passes)."""
    if not out.dry and not out.ok:
        detail = out.note or (out.body[:300] if out.body else "")
        ids = ", ".join(i for i in (out.request_id, out.error_id) if i)
        raise ToolFailure(f"{what}: {out.key} answered {out.status if out.status is not None else 'nothing'}"
                          + (f" ({ids})" if ids else "") + (f" | {detail}" if detail else ""))
    return out


def names_from(ctx: ToolContext, names: list[str] | None, count: int | None, prefix: str, start: int = 1) -> list[str]:
    if names:
        return [str(n) for n in names]
    if not count:
        raise ToolError(f"{ctx.spec.name}: give names or count.")
    return [f"{prefix}{i}" for i in range(start, start + count)]


def dataset_value(target: Any, key: str, client: Any = None, live: bool = False) -> str | None:
    """A static value of the target account's dataset (catalog/sweep.yaml), e.g. the read-only currency CURR1. An account
    without one (the RTPE-EC accounts) gets the value its datasets' discovery rule reads from the tenant's own lists
    (catalog/sweep.yaml ec-own: the first currency of its list, read-only, a value only) when a client is given; in a
    dry run the placeholder of that read."""
    from .. import catalog

    cfg = catalog.load("sweep")
    for name in target.service_account.datasets:
        static = ((cfg.get("datasets") or {}).get(name) or {}).get("static") or {}
        if key in static:
            return str(static[key])
    if client is None:
        return None
    from ..sweep import Resolver, Unresolved, fetcher

    _, discover = Resolver(target)._rules()
    rule = discover.get(key)
    if not rule or rule.get("for_param"):
        return None
    try:
        return Resolver(target, fetcher(client) if live else None)._discover(key, rule)
    except Unresolved:
        return None


def expect_values(ctx: ToolContext, label: str, got: dict[str, Any], expected: dict[str, Any]) -> bool:
    ok = True
    for key, want in expected.items():
        have = got.get(key)
        same = str(have) == str(want)
        if not same:
            try:
                same = float(have) == float(want)
            except (TypeError, ValueError):
                same = False
        ok &= ctx.check(f"{label}:{key}", same, f"got {have!r}, expected {want!r}")
    return ok
