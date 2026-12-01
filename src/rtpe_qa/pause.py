"""Realm write and load policy (`writes` and `load` in catalog/realms.yaml). Reads are never limited; dry runs plan as usual.

writes:
- all (the default): no extra limit (account, tenant and long-run policies still apply);
- smoke: user decision 2026-11-28 for qa1, which shares qa2's data (verified-behavior realm-twins-share-data): qa1 may be
  used to create and delete data with smoke tests. Allowed: the agent's small create -> evaluate -> delete flows (tool
  sessions and recipes in the smoke, e2e and functional suites, approved cleanups), tools sized within
  `smoke_max_items` per list or count, the external suites' smoke scenarios (k6 suite `smoke` and its cleanup) and, where
  load is allowed, the small run-owned fixture of a read load (a few run-tagged objects created before the load and
  deleted after it, never written under load). Refused: security probes on writes and every other external writer
  (data setup, mass creates);
- none: reads only.

load:
- all (the default where writes is all): the general limits apply (the capacity budget of the serving cluster, the
  long-run limit of rtpe_qa.longrun, the account's policy);
- none (the default where writes is smoke or none): no load of any kind.
User decision 2026-12-01: load in qa1 is allowed, and wanted, to validate its services (`load: all` for qa1s1; it
replaces "no load in qa1" of 2026-11-28); qa1 writes stay smoke-size.

Checked where live writes and load start: GenericClient.call (writes), rtpe_qa.tools.runner (tool sizes),
rtpe_qa.load.execute (load), executors.run and legacy.run (external suites).
"""

from __future__ import annotations

from typing import Any

from . import catalog
from .target import GuardError

MODES = ("all", "smoke", "none")
LOAD_MODES = ("all", "none")
SMOKE_SUITES = ("smoke", "e2e", "functional")  # the agent's small create -> evaluate -> delete flows
LOAD_SUITES = ("load", "spike", "soak", "customer_like")  # targets of read loads: they write only their small fixture


def _info(realm: str) -> dict[str, Any]:
    return (catalog.load("realms").get("realms") or {}).get(realm) or {}


def mode(realm: str) -> str:
    value = str(_info(realm).get("writes") or "all")
    if value not in MODES:
        raise GuardError(f"catalog/realms.yaml {realm}: writes must be one of {', '.join(MODES)}, got {value!r}.")
    return value


def load_mode(realm: str) -> str:
    value = str(_info(realm).get("load") or ("all" if mode(realm) == "all" else "none"))
    if value not in LOAD_MODES:
        raise GuardError(f"catalog/realms.yaml {realm}: load must be one of {', '.join(LOAD_MODES)}, got {value!r}.")
    return value


def decision(realm: str) -> str:
    return str(_info(realm).get("writes_decision") or "")


def load_decision(realm: str) -> str:
    return str(_info(realm).get("load_decision") or "")


def smoke_limit(realm: str) -> int | None:
    """Most items one tool call may write in a smoke-only realm (None: no limit)."""
    return int(_info(realm).get("smoke_max_items") or 100) if mode(realm) == "smoke" else None


def _refuse(realm: str, what: str, why: str, note: str | None = None) -> GuardError:
    note = decision(realm) if note is None else note
    return GuardError(f"{what}: {why} in {realm}" + (f" ({note})" if note else "") + ". Reads are allowed; dry runs plan as usual.")


def check_write(realm: str, what: str, *, suite: str | None, probe: bool = False) -> None:
    m = mode(realm)
    if m == "all":
        return
    if m == "none":
        raise _refuse(realm, what, "no writes")
    if probe:
        raise _refuse(realm, what, "security probes on writes are not smoke tests: refused")
    if suite in LOAD_SUITES and load_mode(realm) == "all":
        return  # the small run-owned fixture of a read load: created before the load, deleted after it
    if suite not in SMOKE_SUITES:
        raise _refuse(realm, what, f"only smoke tests write (the {', '.join(SMOKE_SUITES)} suites; this target is {suite})")


def check_load(realm: str, what: str) -> None:
    if load_mode(realm) != "all":
        raise _refuse(realm, what, "no load", load_decision(realm) or decision(realm))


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