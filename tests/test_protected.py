from datetime import datetime, timezone

import pytest

from rtpe_qa.protected import DataGuard, ProtectedDataError, new_run_tag, protected_match

TAG = new_run_tag(datetime(2026, 11, 19, 17, 5, tzinfo=timezone.utc), "AB12")


def test_run_tag_format():
    assert TAG == "QA202611191705AB12"
    assert len(new_run_tag()) == len(TAG)
    with pytest.raises(ValueError):
        DataGuard("qa-123")


@pytest.mark.parametrize(
    "kind,name",
    [
        ("dimension", "DIM1"),
        ("dimension", "dim5"),
        ("dimension", "DIM_0"),
        ("dimension", "Products"),
        ("dimension", "DIM-DFGFE-1"),
        ("hierarchy", "DIM-DFGFE-1-H1"),
        ("lookup", "LOOKUP15"),
        ("lookup", "LOOKUP_49"),
        ("lookup", "Lookup-400"),
        ("lookup", "LOOK-DFGFE-3"),
        ("pricing_method", "PM10"),
        ("pricing_method", "PM_1"),
        ("pricing_method", "EvaluationService-HighTraffic"),
        ("currency", "CURR100"),
        ("currency", "CUR1000"),
        ("currency", "CURR_X_1000"),
    ],
)
def test_dataset_objects_are_refused_with_a_precise_reason(kind, name):
    guard = DataGuard(TAG)
    with pytest.raises(ProtectedDataError, match="cataloged dataset"):
        guard.check_write(kind, name)
    for op in ("update", "rename", "upsert"):
        with pytest.raises(ProtectedDataError):
            guard.check_write(kind, name, op=op)


def test_unknown_objects_not_created_by_this_run_are_refused():
    guard = DataGuard(TAG)
    assert protected_match("dimension", "SomethingElse") is None
    with pytest.raises(ProtectedDataError, match="not created by this run"):
        guard.check_write("dimension", "SomethingElse")
    with pytest.raises(ProtectedDataError, match="another run"):
        guard.check_write("dimension", "DIM-QA202611191705ZZZZ-1")


def test_objects_created_by_this_run_are_allowed():
    guard = DataGuard(TAG)
    guard.check_write("dimension", f"DIM-{TAG}-1")
    guard.check_write("lookup", f"LOOK-{TAG}-2", op="update")
    guard.check_write("node", "42", parent=("dimension", f"DIM-{TAG}-1"))


def test_children_of_protected_objects_are_refused():
    guard = DataGuard(TAG)
    with pytest.raises(ProtectedDataError, match="inside"):
        guard.check_write("node", f"node-{TAG}", parent=("dimension", "DIM1"))
    with pytest.raises(ProtectedDataError):
        guard.check_write("lookup_item", "1", parent=("lookup", "LOOKUP1"))


def test_bulk_operations_are_always_refused():
    with pytest.raises(ProtectedDataError, match="bulk"):
        DataGuard(TAG).check_bulk("delete all currencies")
