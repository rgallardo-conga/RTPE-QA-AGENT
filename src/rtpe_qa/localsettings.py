"""Local, git-ignored settings for this machine: rtpe-qa.local.yaml at the repo root (see rtpe-qa.local.example.yaml).

It holds PATHS only, never key material: PRIVATE_KEY_PATH (and optionally PRIVATE_KEY_PATH_<REALM>, e.g.
PRIVATE_KEY_PATH_QA1S1, when a realm uses another key). The environment wins over the file. The MCP server and the CLI
read it so a chat client does not need the variable in its own environment.
"""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

import yaml

from . import catalog

FILE = "rtpe-qa.local.yaml"
ALLOWED = ("PRIVATE_KEY_PATH",)


def path() -> Path:
    return catalog.root() / FILE


def load() -> dict[str, str]:
    p = path()
    if not p.is_file():
        return {}
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    out: dict[str, str] = {}
    for key, value in data.items():
        key = str(key)
        if not any(key == a or key.startswith(a + "_") for a in ALLOWED):
            raise ValueError(f"{FILE}: unknown setting {key!r} (allowed: {', '.join(ALLOWED)}[_<REALM>]).")
        text = str(value or "")
        if "BEGIN" in text or "\n" in text or len(text) > 400:
            raise ValueError(f"{FILE}: {key} must be a path to the key file, never the key itself.")
        out[key] = text
    return out


def environment(env: Mapping[str, str]) -> dict[str, str]:
    """The process environment plus the local settings it does not already set."""
    merged = dict(env)
    for key, value in load().items():
        merged.setdefault(key, value)
    return merged


def for_realm(env: Mapping[str, str], realm: str) -> Mapping[str, str]:
    """PRIVATE_KEY_PATH_<REALM> (e.g. PRIVATE_KEY_PATH_QA1S1) overrides PRIVATE_KEY_PATH for that realm."""
    specific = env.get(f"PRIVATE_KEY_PATH_{realm.upper().replace('-', '_').replace('.', '_')}")
    if specific:
        return {**env, "PRIVATE_KEY_PATH": specific}
    return env


def for_live_run(env: Mapping[str, str], *, live: bool, realm: str | None) -> Mapping[str, str]:
    """The environment of a CLI command: a live run also gets the key PATH of this file (the environment wins;
    PRIVATE_KEY_PATH_<REALM> overrides it for the command's realm). Dry runs get the environment unchanged, so they never
    pick up a key (and never start an external suite's own rehearsal because of one)."""
    if not live:
        return env
    merged: Mapping[str, str] = environment(env)
    if realm:
        from .target import GuardError, canonical_realm

        try:
            merged = for_realm(merged, canonical_realm(realm)[0])
        except GuardError:
            pass  # an unknown realm is refused later, with its own message
    return merged
