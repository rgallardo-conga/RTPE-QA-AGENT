"""Realms whose live writes and load are paused (`paused` in catalog/realms.yaml). Reads stay allowed; dry runs plan as
usual.

Coordinator, 2026-11-28, until the user decides how to use qa1: qa1 shares qa2's data (verified-behavior
realm-twins-share-data), so no writes and no load are sent in qa1. Checked where live writes and load start:
GenericClient.call (recipes, tools, sweeps, security probes, approved cleanups), rtpe_qa.load.execute and the external
suites (executors.run, legacy.run).
"""

from __future__ import annotations

from . import catalog
from .target import GuardError


def reason(realm: str) -> str | None:
    info = (catalog.load("realms").get("realms") or {}).get(realm) or {}
    value = info.get("paused")
    return str(value) if value else None


def check(realm: str, what: str) -> None:
    why = reason(realm)
    if why:
        raise GuardError(f"{what}: live writes and load are paused in {realm} ({why}). Reads are allowed; dry runs plan "
                         "as usual.")
