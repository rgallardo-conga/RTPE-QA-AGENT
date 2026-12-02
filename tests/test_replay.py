"""rtpe-qa session replay: an earlier session's tool calls in a new session (run tag swapped, dataset objects never used
on another tenant). Nothing here sends a request."""

import json

from rtpe_qa import report
from rtpe_qa.tools import replay

OLD, NEW = "QA202612011551Y3OW", "QA202612021310ABCD"


def _ledger(tmp_path, rows):
    folder = tmp_path / OLD
    folder.mkdir()
    lines = [{"type": "open", "tag": OLD, "live": True}] + [{"type": "tool", "planned": False, **r} for r in rows]
    (folder / "ledger.jsonl").write_text("\n".join(json.dumps(r) for r in lines), encoding="utf-8")


def test_replay_swaps_the_run_tag_and_never_uses_dataset_objects_on_another_tenant(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "runs_dir", lambda: tmp_path)
    monkeypatch.setattr(replay, "runs_dir", lambda: tmp_path)
    _ledger(tmp_path, [
        {"tool": "create_dimension", "status": "ok", "invocation": 1, "params": {"name": f"{OLD}_D", "levels": ["L1"]}},
        {"tool": "load_lookup_records", "status": "fail", "invocation": 2,
         "params": {"table": f"{OLD}_L", "currency": "CURR1", "expected": {f"{OLD}_K": 1}}},
        {"tool": "load_lookup_records", "status": "ok", "invocation": 3,
         "params": {"table": f"{OLD}_L", "currency": "CURR1", "expected": {f"{OLD}_K": 1}}},
        {"tool": "read_dimension", "status": "ok", "invocation": 4, "params": {"name": "DIM1", "level": "LEVEL5"}},
        {"tool": "read_currency", "status": "refused", "invocation": 5, "params": {"code": f"{OLD}_C1"}},
    ])
    steps = replay.plan(OLD, NEW, value_map={"CURR1": "USD_OWN"})
    assert steps[0]["params"] == {"name": f"{NEW}_D", "levels": ["L1"]} and steps[0]["skip"] is None
    assert "re-run later" in steps[1]["skip"]
    assert steps[2]["params"] == {"table": f"{NEW}_L", "currency": "USD_OWN", "expected": {f"{NEW}_K": 1}} and not steps[2]["skip"]
    assert "cataloged dataset objects (DIM1)" in steps[3]["skip"]
    assert steps[4]["skip"] == f"refused in {OLD}"
    unmapped = replay.plan(OLD, NEW)  # without a map the dataset currency is never sent on another tenant
    assert "CURR1" in unmapped[2]["skip"]
    assert [s["tool"] for s in replay.plan(OLD, NEW, only={"create_dimension"}) if not s["skip"]] == ["create_dimension"]
