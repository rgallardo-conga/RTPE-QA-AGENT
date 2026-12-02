"""Shared test setup."""

import pytest

from rtpe_qa import quiet, routing

REAL_WINDOWS = quiet.windows


@pytest.fixture(autouse=True)
def nominal_serving(monkeypatch):
    """Tests do not depend on what `rtpe-qa route-check --record` measured (catalog/serving.yaml): by default no entrance
    has a measurement, so every realm's hosts use its own (nominal) cluster. A test that needs measurements patches
    rtpe_qa.routing._entrances itself."""
    monkeypatch.setattr(routing, "_entrances", lambda origin_: {})


@pytest.fixture(autouse=True)
def no_busy_windows(monkeypatch):
    """Tests do not depend on the wall clock: by default no daily-pipeline busy window applies (rtpe_qa.quiet), so no
    live path reads Prometheus. tests/test_quiet.py uses the real windows (the `busy_windows` fixture)."""
    monkeypatch.setattr(quiet, "windows", lambda cluster=None: [])


@pytest.fixture()
def busy_windows(monkeypatch):
    monkeypatch.setattr(quiet, "windows", REAL_WINDOWS)
