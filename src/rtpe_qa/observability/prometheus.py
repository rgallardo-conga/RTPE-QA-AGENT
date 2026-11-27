"""Prometheus client. Read-only: only GET requests are ever sent.

Endpoints come from catalog/observability.yaml (prometheus_endpoints). Today no token is needed from
the user's network; PROM_TOKEN / GRAFANA_TOKEN are used as a bearer token when set.
"""

from __future__ import annotations

import os
import re
from typing import Any, Mapping

from .. import catalog
from ..http import Http


class PromError(Exception):
    pass


class PromClient:
    def __init__(self, base_url: str, http: Http, headers: dict[str, str] | None = None):
        self.base_url = base_url.rstrip("/")
        self.http = http
        self.headers = headers or {}

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = self.http.request("GET", f"{self.base_url}/api/v1/{path}", params=params, headers=self.headers)
        if response.status_code != 200:
            raise PromError(f"Prometheus {path} answered HTTP {response.status_code}.")
        body = response.json()
        if body.get("status") != "success":
            raise PromError(f"Prometheus {path} failed: {body.get('errorType', 'unknown error')}.")
        return body["data"]

    def instant(self, query: str, at: float | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"query": query}
        if at is not None:
            params["time"] = at
        return self._get("query", params)["result"]

    def range(self, query: str, start: float, end: float, step: str = "60s") -> list[dict[str, Any]]:
        return self._get("query_range", {"query": query, "start": start, "end": end, "step": step})["result"]

    def label_values(self, label: str) -> list[str]:
        return self._get(f"label/{label}/values")

    def metric_names(self, pattern: str) -> list[str]:
        regex = re.compile(pattern, re.IGNORECASE)
        return [name for name in self.label_values("__name__") if regex.search(name)]

    def count_targets(self) -> int:
        result = self.instant("count(up)")
        return int(float(result[0]["value"][1])) if result else 0


def for_realm(realm: str, http: Http, env: Mapping[str, str] | None = None) -> PromClient:
    env = os.environ if env is None else env
    endpoints = catalog.load("observability")["prometheus_endpoints"]
    if realm not in endpoints:
        raise PromError(f"No Prometheus endpoint is cataloged for realm {realm!r} (catalog/observability.yaml).")
    endpoint = endpoints[realm]
    if endpoint["kind"] == "direct":
        token = env.get("PROM_TOKEN")
        base = endpoint["base"]
    elif endpoint["kind"] == "grafana_proxy":
        token = env.get("GRAFANA_TOKEN")
        base = f"{endpoint['base']}/api/datasources/proxy/uid/{endpoint['datasource_uid']}"
    else:
        raise PromError(f"Unknown endpoint kind {endpoint['kind']!r}.")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return PromClient(base, http, headers)
