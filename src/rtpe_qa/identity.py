"""Who am I: the tenant and environment the services resolve for a service account (read-only).

The access tokens are encrypted (JWE: five segments), so their claims cannot be read on the client. uom GET
/api/user-details answers what the service reads from the token: tenant id and name, environment id and name. Only those
four fields are kept and shown; the token is never printed or stored. Used to fill catalog/service-accounts.yaml where
an account's tenant or environment is unknown, and to check the catalog against what the services see.
"""

from __future__ import annotations

from typing import Any

from .generic import GenericClient, PlannedCall
from .target import GuardError, Target

FIELDS = ("tenantId", "tenantName", "environmentId", "environmentName")
SOURCE = "uom GET /api/user-details (rtpe-qa whoami --live): what the service reads from the account's token"


def plan(client: GenericClient) -> PlannedCall:
    return client.plan("uom", "getLoginInformation")


def read(client: GenericClient) -> dict[str, Any]:
    res = client.call(plan(client), max_chars=300)
    if res.status != 200 or not isinstance(res.data, dict):
        raise GuardError(f"GET /user-details answered {res.status}: {res.body[:200]}")
    return {k: res.data.get(k) for k in FIELDS}


def compare(target: Target, identity: dict[str, Any]) -> tuple[str, list[str]]:
    """('match' | 'not cataloged' | 'mismatch', lines) between the catalog and what the service resolved."""
    sa = target.service_account
    pairs = (("tenant_id", sa.tenant_id, identity.get("tenantId")), ("environment_id", sa.environment_id, identity.get("environmentId")))
    lines, verdict = [], "match"
    for field, cataloged, seen in pairs:
        if not cataloged:
            lines.append(f"{field}: not in catalog/service-accounts.yaml; the service sees {seen}")
            verdict = "not cataloged" if verdict == "match" else verdict
        elif str(cataloged) != str(seen):
            lines.append(f"{field}: MISMATCH: catalog {cataloged}, the service sees {seen}")
            verdict = "mismatch"
        else:
            lines.append(f"{field}: {seen} (matches the catalog)")
    return verdict, lines
