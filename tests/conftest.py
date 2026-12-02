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


@pytest.fixture()
def approvals(monkeypatch, tmp_path):
    """The catalog's approvals and restricted tools (catalog/approvals.yaml, read only) plus test approvals, and a scratch
    consumption record: approvals(id, {account: [realms]}, commands=[...], tools=[...], once=False, closed=None) adds
    one and returns its id."""
    import copy

    from rtpe_qa.tools import tenancy

    raw: dict = copy.deepcopy(tenancy._approvals_raw())
    raw.setdefault("approvals", [])
    monkeypatch.setattr(tenancy, "_approvals_raw", lambda: raw)
    monkeypatch.setattr(tenancy, "consumed_path", lambda: tmp_path / "approvals-consumed.yaml")

    def add(approval_id: str, accounts: dict, *, commands=None, tools=None, once: bool = False, closed: str | None = None) -> str:
        raw["approvals"].append({"id": approval_id, "date": "2026-12-02", "by": "user (test)", "accounts": accounts,
                                 "commands": commands or [], "tools": tools or [], **({"once": True} if once else {}),
                                 **({"closed": closed, "closed_why": "test"} if closed else {})})
        return approval_id

    return add
