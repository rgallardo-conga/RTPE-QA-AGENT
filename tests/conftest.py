"""Shared test setup."""

import pytest

from rtpe_qa import routing


@pytest.fixture(autouse=True)
def nominal_serving(monkeypatch):
    """Tests do not depend on what `rtpe-qa route-check --record` measured (catalog/serving.yaml): by default no entrance
    has a measurement, so every realm's hosts use its own (nominal) cluster. A test that needs measurements patches
    rtpe_qa.routing._entrances itself."""
    monkeypatch.setattr(routing, "_entrances", lambda origin_: {})
