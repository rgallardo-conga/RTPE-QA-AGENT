"""Run reports: runs/<testid>/report.json and report.md (runs/ is git-ignored). Redacted before writing."""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import catalog
from .redact import redact_object
from .target import Target


def runs_dir() -> Path:
    return catalog.root() / "runs"


def write(testid: str, kind: str, target: Target, *, live: bool, summary_text: str, data: Any, ok: bool | None,
          next_step: str = "") -> Path:
    from . import routing

    folder = runs_dir() / testid
    folder.mkdir(parents=True, exist_ok=True)
    sa = target.service_account
    serving = routing.serving(target.realm, target.namespace, tenant=sa.tenant_id,  # the cluster that serves the entrance for this tenant
                              environment=sa.environment_id)
    meta = {
        "testid": testid,
        "kind": kind,
        "when_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "live": live,
        "result": None if ok is None else ("pass" if ok else "fail"),
        "where": {"realm": target.realm, "alias": target.alias, "cloud": target.cloud, "tier": target.tier,
                  "namespace": target.namespace, "suite": target.suite},
        "who": {"service_account": sa.name, "service_account_id": sa.id, "tenant": sa.tenant_id, "environment": sa.environment_id},
        "serving": serving.as_dict(),
    }
    payload = {**meta, "data": redact_object(_plain(data))}
    (folder / f"{kind}.json").write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    md = [f"# {kind} - {testid}", "",
          f"- What: {kind} ({'live' if live else 'dry run'})",
          f"- Where: {target.realm} ({target.cloud}, {target.tier}), {target.namespace}",
          f"- Served by: {serving.text()}",
          f"- Who: {sa.name} ({sa.id}), tenant {sa.tenant_id}",
          f"- Result: {meta['result'] or 'n/a'}",
          f"- Next step: {next_step or '-'}", "", "```", summary_text, "```", ""]
    path = folder / f"{kind}.md"
    path.write_text("\n".join(md), encoding="utf-8")
    return path


def _plain(value: Any) -> Any:
    if is_dataclass(value):
        return {k: _plain(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "key") and hasattr(value, "operation_id"):
        return value.key
    return value
