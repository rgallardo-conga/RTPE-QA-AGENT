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


def test_signin_is_read_from_the_apps_own_calls_and_session_storage_returns_only_to_its_origin():
    assert not ui.signed_in(["/api/version"]) and not ui.signed_in([])
    assert ui.signed_in(["/api/version", "/api/menus"]) and ui.signed_in(["/api/gateway/lookup"])
    script = ui.restore_script("https://rtpe.staging.proscloud.com", {"oidc.user": "x"})
    assert script.startswith('if (location.origin === "https://rtpe.staging.proscloud.com")') and "sessionStorage.setItem" in script
