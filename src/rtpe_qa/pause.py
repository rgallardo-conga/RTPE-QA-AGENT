"""Realm write policy (`writes` in catalog/realms.yaml). Reads are never limited; dry runs plan as usual.

- all (the default): no extra limit (account, tenant and long-run policies still apply);
- smoke: user decision 2026-11-28 for qa1, which shares qa2's data (verified-behavior realm-twins-share-data): qa1 may be
  used to create and delete data with smoke tests. Allowed: the agent's small create -> evaluate -> delete flows (tool
  sessions and recipes in the smoke, e2e and functional suites, approved cleanups), tools sized within
  `smoke_max_items` per list or count, and the external suites' smoke scenarios (k6 suite `smoke` and its cleanup).
  Refused: load of any kind, security probes on writes, and every other external writer (data setup, mass creates);
- none: reads only.

Checked where live writes and load start: GenericClient.call (writes), rtpe_qa.tools.runner (tool sizes),
rtpe_qa.load.execute (load), executors.run and legacy.run (external suites).
"""

from __future__ import annotations

from typing import Any

from . import catalog
from .target import GuardError

MODES = ("all", "smoke", "none")
SMOKE_SUITES = ("smoke", "e2e", "functional")  # the agent's small create -> evaluate -> delete flows


def _info(realm: str) -> dict[str, Any]:
    return (catalog.load("realms").get("realms") or {}).get(realm) or {}


def mode(realm: str) -> str:
    value = str(_info(realm).get("writes") or "all")
    if value not in MODES:
        raise GuardError(f"catalog/realms.yaml {realm}: writes must be one of {', '.join(MODES)}, got {value!r}.")
    return value


def decision(realm: str) -> str:
    return str(_info(realm).get("writes_decision") or "")


def smoke_limit(realm: str) -> int | None:
    """Most items one tool call may write in a smoke-only realm (None: no limit)."""
    return int(_info(realm).get("smoke_max_items") or 100) if mode(realm) == "smoke" else None


def _refuse(realm: str, what: str, why: str) -> GuardError:
    note = decision(realm)
    return GuardError(f"{what}: {why} in {realm}" + (f" ({note})" if note else "") + ". Reads are allowed; dry runs plan as usual.")


def check_write(realm: str, what: str, *, suite: str | None, probe: bool = False) -> None:
    m = mode(realm)
    if m == "all":
        return
    if m == "none":
        raise _refuse(realm, what, "no writes")
    if probe:
        raise _refuse(realm, what, "security probes on writes are not smoke tests: refused")
    if suite not in SMOKE_SUITES:
        raise _refuse(realm, what, f"only smoke tests write (the {', '.join(SMOKE_SUITES)} suites; this target is {suite})")


def check_load(realm: str, what: str) -> None:
    if mode(realm) != "all":
        raise _refuse(realm, what, "no load")


def check_external(realm: str, what: str, *, writes: bool, long: bool, smoke: bool) -> None:
    if long:
        check_load(realm, what)
    if writes:
        m = mode(realm)
        if m == "none" or (m == "smoke" and not smoke):
            raise _refuse(realm, what, "only smoke tests write (an external suite's smoke scenario)")


def check_sizes(realm: str, what: str, sizes: dict[str, int]) -> None:
    """Smoke tests use little data: no list or count parameter of a writing tool above smoke_max_items."""
    limit = smoke_limit(realm)
    big = {k: n for k, n in sizes.items() if limit is not None and n > limit}
    if big:
        raise _refuse(realm, what, "smoke tests use little data: " + ", ".join(f"{k}={n}" for k, n in big.items())
                      + f" is above {limit} items")