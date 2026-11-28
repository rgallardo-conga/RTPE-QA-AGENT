"""Pronto UI suite: the parts that need no browser (URL, saved sign-in handling, refusal without it)."""

import pytest

from rtpe_qa import ui
from rtpe_qa.target import GuardError, resolve_target


def test_lookup_page_url_and_signin_state_without_content(tmp_path, monkeypatch):
    assert ui.base_url(resolve_target("qa2", suite="health", env={})) == "https://rtpe.staging.proscloud.com"
    assert ui.base_url(resolve_target("qa1", suite="health", env={})) == "https://rtpe.qa1s1.congacloud.com"
    monkeypatch.setattr(ui, "root", lambda: tmp_path)
    assert ui.status("staging")["signed_in"] is False
    with pytest.raises(GuardError, match="rtpe-qa ui login --realm qa2"):
        ui.run("qa2", out_dir=tmp_path / "out", env={})
    path = ui.auth_path("staging")
    path.parent.mkdir(parents=True)
    path.write_text('{"cookies": [{"name": "session", "value": "SECRET-VALUE"}]}', encoding="utf-8")
    state = ui.status("staging")
    assert state["signed_in"] is True and "age_hours" in state and "SECRET-VALUE" not in str(state)
