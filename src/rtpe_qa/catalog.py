"""Loads the YAML catalogs in ./catalog. The catalogs are the single source of truth for realms,
service accounts, datasets and observability endpoints."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

CATALOG_FILES = (
    "realms",
    "service-accounts",
    "datasets",
    "services",
    "observability",
    "credentials",
    "executors",
    "verified-behavior",
    "triage-candidates",
    "capacity",
    "pipelines",
    "generic-client",
    "coverage",
    "sweep",
    "load-profiles",
    "security",
    "test-types",
    "legacy-k6",
    "suite-routes",
    "lifecycles",
    "leftovers",
    "verified-live",
    "approved-cleanups",
    "load-reads",
    "approvals",
    "serving",
    "route-check",
)


def root() -> Path:
    override = os.environ.get("RTPE_QA_ROOT")
    if override:
        return Path(override)
    # src/rtpe_qa/catalog.py -> repo root
    return Path(__file__).resolve().parents[2]


@lru_cache(maxsize=None)
def load(name: str) -> Any:
    path = root() / "catalog" / f"{name}.yaml"
    with path.open("r", encoding="utf-8") as handle:
        return yaml.load(handle, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))  # libyaml when available
