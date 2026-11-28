"""The only place that sends HTTP requests to RTPE services.

DRY_RUN backstop: while dry_run is True every request raises DryRunViolation, so a code path that
is not dry-run aware fails loudly instead of quietly writing to a live tenant.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx


class DryRunViolation(RuntimeError):
    """A request was attempted while DRY_RUN is on."""


@dataclass
class CallRecord:
    method: str
    url: str  # without the query string
    status: int | None
    elapsed_ms: float
    error: str | None = None


@dataclass
class Http:
    dry_run: bool = True
    # seconds; RTPE_QA_HTTP_TIMEOUT overrides it (slow paths: a currency delete took 17.7 s in Control Developers qa1)
    timeout: float = field(default_factory=lambda: float(os.environ.get("RTPE_QA_HTTP_TIMEOUT") or 30.0))
    transport: httpx.BaseTransport | None = None
    calls: list[CallRecord] = field(default_factory=list)
    _client: httpx.Client | None = field(default=None, init=False, repr=False)

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=self.timeout, transport=self.transport)
        return self._client

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        json: Any = None,
        content: str | bytes | None = None,
    ) -> httpx.Response:
        if self.dry_run:
            raise DryRunViolation(
                f"DRY_RUN is on: refusing {method} {urlsplit(url).path or '/'}. "
                "Pass --live (or DRY_RUN=false) to send requests."
            )
        merged = {"User-Agent": "rtpe-qa-agent/0.1"}
        merged.update(headers or {})
        shown = url.split("?", 1)[0]
        started = time.perf_counter()
        try:
            response = self._get_client().request(
                method, url, headers=merged, params=params, data=data, json=json, content=content
            )
        except httpx.HTTPError as exc:
            elapsed = (time.perf_counter() - started) * 1000
            self.calls.append(CallRecord(method, shown, None, elapsed, type(exc).__name__))
            raise
        elapsed = (time.perf_counter() - started) * 1000
        self.calls.append(CallRecord(method, shown, response.status_code, elapsed))
        return response

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
