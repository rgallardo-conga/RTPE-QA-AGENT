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


# Coordinator instruction 2026-12-01 (CLAUDE.md rule 2): read only these Prometheus (keys of catalog/observability.yaml
# prometheus_endpoints): staging = PrometheusAKSQA2 (cluster qa2usc, Grafana proxy) and qa1s1 = prometheus.qa1s1. Never
# another Grafana datasource, never a global Prometheus that aggregates other realms, preview or prod included.
ALLOWED_REALMS = ("staging", "qa1s1")


def _endpoint_base(endpoint: Mapping[str, Any]) -> str:
    if endpoint["kind"] == "direct":
        return str(endpoint["base"]).rstrip("/")
    if endpoint["kind"] == "grafana_proxy":
        return f"{str(endpoint['base']).rstrip('/')}/api/datasources/proxy/uid/{endpoint['datasource_uid']}"
    raise PromError(f"Unknown endpoint kind {endpoint['kind']!r}.")


def allowed_bases() -> set[str]:
    endpoints = catalog.load("observability")["prometheus_endpoints"]
    return {_endpoint_base(endpoints[r]) for r in ALLOWED_REALMS if r in endpoints}


class PromClient:
    def __init__(self, base_url: str, http: Http, headers: dict[str, str] | None = None):
        self.base_url = base_url.rstrip("/")
        if self.base_url not in allowed_bases():
            raise PromError(f"{self.base_url} is not a Prometheus the agent may read: only PrometheusAKSQA2 (qa2usc) and "
                            "prometheus.qa1s1 (coordinator instruction 2026-12-01, CLAUDE.md rule 2).")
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
    if realm not in ALLOWED_REALMS or realm not in endpoints:
        raise PromError(f"No Prometheus the agent may read for {realm!r}: only {', '.join(ALLOWED_REALMS)} "
                        "(catalog/observability.yaml prometheus_endpoints; coordinator instruction 2026-12-01).")
    endpoint = endpoints[realm]
    token = env.get("PROM_TOKEN") if endpoint["kind"] == "direct" else env.get("GRAFANA_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return PromClient(_endpoint_base(endpoint), http, headers)
