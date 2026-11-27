import base64
import json

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from rtpe_qa.auth import APP_IDS, DRY_RUN_TOKEN, AuthError, TokenProvider, build_assertion, load_private_key
from rtpe_qa.http import DryRunViolation, Http
from rtpe_qa.target import resolve_target


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture()
def key_file(tmp_path, key):
    path = tmp_path / "privatekey.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return path


def _b64d(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def test_assertion_claims_and_signature(key):
    jwt = build_assertion(
        key=key,
        service_account_id="sa-1",
        app_id=APP_IDS["PODPPS"]["evaluation"],
        auth_url="https://login.staging.proscloud.com",
        now=1_000,
    )
    head, body, sig = jwt.split(".")
    assert json.loads(_b64d(head)) == {"alg": "RS256", "typ": "JWT"}
    claims = json.loads(_b64d(body))
    assert claims["iss"] == "urn:pros:portal:acct:sa-1"
    assert claims["aud"] == "https://login.staging.proscloud.com"
    assert claims["scope"] == "urn:pros:portal:app:" + APP_IDS["PODPPS"]["evaluation"]
    assert (claims["iat"], claims["exp"]) == (1_000, 4_600)
    key.public_key().verify(_b64d(sig), f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())


def test_missing_or_bad_key_errors_are_actionable_and_redacted(tmp_path):
    with pytest.raises(AuthError, match="PRIVATE_KEY_PATH is required"):
        load_private_key(None)
    bad = tmp_path / "secret-dir" / "nokey.pem"
    bad.parent.mkdir()
    bad.write_text("not a key")
    with pytest.raises(AuthError) as info:
        load_private_key(str(bad))
    assert "nokey.pem" in str(info.value) and "secret-dir" not in str(info.value)


def test_dry_run_is_fully_offline():
    target = resolve_target("qa2", suite="health", env={})
    http = Http(dry_run=True)
    tokens = TokenProvider(target, http, dry_run=True, env={})  # no key needed
    assert tokens.token("evaluation") == DRY_RUN_TOKEN
    assert tokens.token("prontoui") == DRY_RUN_TOKEN
    with pytest.raises(AuthError, match="Unknown service"):  # typos still fail in a rehearsal
        tokens.token("nope")
    with pytest.raises(DryRunViolation):
        http.request("GET", "https://example.test/x")
    assert http.calls == []


def test_live_token_flow_caches_and_uses_scope(key_file):
    target = resolve_target("qa2", suite="health", env={})
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"access_token": "tok-" + str(len(seen)) * 12, "expires_in": 7200})

    http = Http(dry_run=False, transport=httpx.MockTransport(handler))
    now = [1_000.0]
    tokens = TokenProvider(target, http, dry_run=False, key_path=str(key_file), clock=lambda: now[0])
    first = tokens.token("prontoui")  # scope key is rtpe
    assert tokens.token("prontoui") == first and len(seen) == 1  # cached
    assert str(seen[0].url) == "https://login.staging.proscloud.com/api/login/oauth2/token"
    form = dict(x.split("=", 1) for x in seen[0].content.decode().split("&"))
    assert form["grant_type"].startswith("urn%3Aietf")
    claims = json.loads(_b64d(form["assertion"].split(".")[1]))
    assert claims["scope"].endswith(APP_IDS["PODPPS"]["rtpe"])
    now[0] += 7200  # past the early-refresh window
    assert tokens.token("prontoui") != first and len(seen) == 2


def test_failed_token_request_never_echoes_secrets(key_file):
    target = resolve_target("qa2", suite="health", env={})
    handler = lambda request: httpx.Response(  # noqa: E731
        401, json={"error": "invalid_client", "error_description": "bad assertion", "access_token": "z" * 30}
    )
    http = Http(dry_run=False, transport=httpx.MockTransport(handler))
    tokens = TokenProvider(target, http, dry_run=False, key_path=str(key_file))
    with pytest.raises(AuthError) as info:
        tokens.token("evaluation")
    assert "invalid_client" in str(info.value) and "z" * 30 not in str(info.value)
