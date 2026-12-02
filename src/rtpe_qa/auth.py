"""JWT-bearer OAuth2 authentication for RTPE services. Port of tools/k6 auth (RTPE performance suite).

* The signing key is read from PRIVATE_KEY_PATH only. There is no default path.
* Tokens, assertions and key contents are never logged: errors go through redact_*.
* Under dry run nothing is read, signed or sent; a fake stand-in token is returned.
"""

from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .http import Http
from .redact import redact_body, redact_path
from .target import Target

DRY_RUN_TOKEN = "DRY_RUN.no-token-requested"

# Public OAuth2 scope identifiers (the app-id part of the `scope` claim). Not secrets.
APP_IDS = {
    "POD": {
        "evaluation": "fa15e235-dacc-4703-8ac2-4815776a657d",
        "conversion": "5f4453d8-585d-11e7-907b-a6006ad3dba0",
        "lookup": "95777062-2e5e-4913-aacf-77caf9138e4e",
        "dimension": "5df4576b-afeb-4dc8-933b-423a463ac8f7",
        "uom": "31ed4147-a984-4a95-bac5-5524c5756bcf",
        "rtpe": "581fcf9d-147b-40d6-a16e-ac73b92849d7",
    },
    "PODPPS": {
        "evaluation": "54fa54cc-36e7-455e-8a9c-3661afc38714",
        "conversion": "5e764011-b516-4961-99eb-596e62f09394",
        "lookup": "693b8367-22dd-4b97-b96f-62173642582c",
        "dimension": "fd352df9-1f25-4167-bb57-6370ea38af7c",
        "uom": "31ed4147-a984-4a95-bac5-5524c5756bcf",
        "rtpe": "581fcf9d-147b-40d6-a16e-ac73b92849d7",
    },
}
ACCOUNT_URN = "urn:pros:portal:acct:"
APP_URN = "urn:pros:portal:app:"
TOKEN_PATH = "/api/login/oauth2/token"
EARLY_REFRESH_SECONDS = 1200


class AuthError(Exception):
    pass


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def load_private_key(path: str | None) -> rsa.RSAPrivateKey:
    if not path:
        raise AuthError(
            "PRIVATE_KEY_PATH is required and has no default. Set it to the path of the PEM private key "
            "(for example: set PRIVATE_KEY_PATH=C:\\RAFA\\pem\\Staging\\privatekey.pem)."
        )
    try:
        key = serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
    except (OSError, ValueError, TypeError):
        raise AuthError(
            f"Could not read a PEM private key at {redact_path(path)}. "
            "Check that PRIVATE_KEY_PATH points at a readable, unencrypted PEM private key."
        ) from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise AuthError("The private key is not an RSA key.")
    return key


def authorize(account: str, realm: str, *, rehearsal: bool = False) -> None:
    """The gate of every live use of an account: credentials are released only through it (TokenProvider before a token
    request, signing_key_path before the key reaches k6, the legacy scripts or Playwright). An account that needs the
    user's approval before every use is refused unless the approval in effect covers the account, the realm and what
    runs (rtpe_qa.tools.tenancy.check_live_use). A rehearsal (an external suite's own DRY_RUN) never uses up a one-time
    approval. Raises PolicyError (a GuardError): nothing was sent."""
    from .tools import tenancy

    tenancy.check_live_use(account, realm, tenancy.current_grant(), consume_once=not rehearsal)


def signing_key_path(account: str, realm: str, env: Mapping[str, str], *, rehearsal: bool = False) -> str:
    """The signing key's path for an external runner, after authorize(): the only way the key reaches a child process."""
    from .target import GuardError

    authorize(account, realm, rehearsal=rehearsal)
    path = env.get("PRIVATE_KEY_PATH")
    if not path:
        raise GuardError("PRIVATE_KEY_PATH is not set.")
    return path


def build_assertion(
    *, key: rsa.RSAPrivateKey, service_account_id: str, app_id: str, auth_url: str, now: int | None = None
) -> str:
    issued = int(time.time()) if now is None else now
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {
        "iss": f"{ACCOUNT_URN}{service_account_id}",
        "aud": auth_url,
        "scope": f"{APP_URN}{app_id}",
        "iat": issued,
        "exp": issued + 3600,
    }
    encode = lambda obj: _b64url(json.dumps(obj, separators=(",", ":")).encode("utf-8"))  # noqa: E731
    signing_input = f"{encode(header)}.{encode(payload)}"
    signature = key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64url(signature)}"


@dataclass
class _Cached:
    token: str
    refresh_at: float


class TokenProvider:
    """Per-service access tokens with early refresh."""

    def __init__(
        self,
        target: Target,
        http: Http,
        *,
        dry_run: bool,
        key_path: str | None = None,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.target = target
        self.http = http
        self.dry_run = dry_run
        self._key_path = key_path
        self._env = os.environ if env is None else env
        self._clock = clock
        self._key: rsa.RSAPrivateKey | None = None
        self._cache: dict[str, _Cached] = {}
        self._granted: object = _NOT_YET  # the grant authorize() passed for (rtpe_qa.tools.tenancy.Grant or None)

    def _scope_name(self, service: str) -> str:
        scope = self.target.host_service(service)
        apps = APP_IDS[self.target.namespace]
        if scope not in apps:
            raise AuthError(f"Unknown service {service!r}. Known: {', '.join(sorted(apps))}.")
        return scope

    def token(self, service: str) -> str:
        scope = self._scope_name(service)  # validated even in dry run, so typos fail in rehearsal
        if self.dry_run:
            return DRY_RUN_TOKEN
        gap = self.target.service_account.denied_reason(service)
        if gap:  # a request known to be refused is never sent (catalog/service-accounts.yaml by_realm.denied_services)
            raise AuthError(f"account gap: {self.target.service_account.name} may not call {service} in {self.target.realm} "
                            f"({gap}); no token was requested.")
        self._authorize()
        cached = self._cache.get(scope)
        if cached and self._clock() < cached.refresh_at:
            return cached.token
        if self._key is None:
            self._key = load_private_key(self._key_path or self._env.get("PRIVATE_KEY_PATH"))
        assertion = build_assertion(
            key=self._key,
            service_account_id=self.target.service_account.id,
            app_id=APP_IDS[self.target.namespace][scope],
            auth_url=self.target.auth_url,
            now=int(self._clock()),
        )
        response = self.http.request(
            "POST",
            f"{self.target.auth_url}{TOKEN_PATH}",
            data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
        )
        if response.status_code != 200:
            raise AuthError(
                f"Token request for {scope!r} failed with status {response.status_code}: "
                f"{redact_body(response.content)}"
            )
        try:
            body = response.json()
            token = body["access_token"]
            expires_in = int(body.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError):
            raise AuthError(f"Token response for {scope!r} did not contain access_token.") from None
        refresh_at = self._clock() + max(expires_in - EARLY_REFRESH_SECONDS, 60)
        self._cache[scope] = _Cached(token, refresh_at)
        return token

    def _authorize(self) -> None:
        """authorize() once per grant in effect: no token is requested, nor a cached one handed out, for an account that
        needs the user's approval unless the approval in effect covers it."""
        from .tools import tenancy

        grant = tenancy.current_grant()
        if self._granted is grant:
            return
        authorize(self.target.service_account.name, self.target.realm)
        self._granted = grant


_NOT_YET = object()
