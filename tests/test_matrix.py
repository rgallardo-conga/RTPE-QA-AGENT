"""Endpoint x test-type matrix (rtpe_qa.coverage) and component manifests (rtpe_qa.manifests)."""

import json

import pytest

from rtpe_qa import catalog, coverage, manifests, openapi


def test_executor_registry():
    ids = {a.id for a in coverage.assets()}
    assert {"health", "eval-smoke", "probe-lookup", "sweep", "security", "recipe:e2e-mini", "load:evaluation-dataset1",
            "k6:smoke", "k6:health", "legacy:RTPE/create-rtpe-data.js", "pw:verify", "pw:gateway"} <= ids
    health = coverage.asset("health")
    assert len(health.ops) == 22 and health.ops == coverage.asset("k6:health").ops  # the agent mirrors the k6 health check
    assert coverage.asset("legacy:uom/load-uoms.js").blocked
    with pytest.raises(KeyError):
        coverage.asset("nope")


def test_matrix_shape_and_gaps():
    m = coverage.build_matrix()
    assert len(m["operations"]) == len(openapi.load_operations()) == 519
    assert m["columns"][-1] == "ui" and len(m["columns"]) == 9
    assert all(row["columns"]["ui"]["covered"] == 0 for row in m["summary"].values())
    assert any(g.startswith("ui: no executor") for g in m["gaps"])
    get_values = m["operations"]["evaluation.getValues"]
    assert {"smoke", "functional", "load", "performance", "soak/spike/stress"} <= set(get_values["cells"])
    assert "evaluate_price_items" in get_values["components"]
    assert "sweep" in m["operations"]["lookup.getTableMetadataByName"]["cells"]["contract"]
    total = sum(r["total"] for r in m["summary"].values())
    assert total == 519 and sum(r["any"] for r in m["summary"].values()) <= total
    one = coverage.build_matrix("uom")
    assert list(one["summary"]) == ["uom"] and len(one["operations"]) == 60


def test_published_matrix_is_generated_from_code():
    """docs/test-matrix.md and .json must be the generator's output (rtpe-qa matrix --write), never hand edits."""
    m = coverage.build_matrix()
    docs = catalog.root() / "docs"
    assert (docs / "test-matrix.md").read_text(encoding="utf-8") == coverage.matrix_markdown(m), "run: rtpe-qa matrix --write"
    assert json.loads((docs / "test-matrix.json").read_text(encoding="utf-8")) == json.loads(coverage.matrix_json(m))


def test_component_manifests_are_valid():
    assert manifests.validate() == []
    comps = manifests.load_all()
    services = {c.service for c in comps.values()}
    assert {"conversion", "dimension", "evaluation", "lookup", "prontoui", "uom", "all"} <= services
    assert comps["create_dimension"].cleanup == "delete_dimension" and comps["delete_dimension"].destructive
    assert "recipe:e2e-mini" in manifests.executor_assets(comps["create_dimension"])


def test_broken_manifests_are_reported(tmp_path, monkeypatch):
    (tmp_path / "bad_writer.yaml").write_text(
        "name: bad_writer\nservice: lookup\ndescription: x\noperations: [lookup.createTableMetadata]\ninputs: []\noutputs: []\n"
        "requires: [nothing_like_this]\nproduces: [table]\ndestructive: false\nprod_safe: true\ncleanup: null\n"
        "executor: {k6_legacy: RTPE/nope.js, recipe: 'e2e-mini#create_currency', playwright: tests/api/e2e/none.spec.ts}\n",
        encoding="utf-8")
    (tmp_path / "unknown_op.yaml").write_text(
        "name: unknown_op\nservice: lookup\ndescription: x\noperations: [lookup.nope]\ninputs: []\noutputs: []\nrequires: []\n"
        "produces: []\ndestructive: false\nprod_safe: true\ncleanup: null\nexecutor: {call: lookup.nope}\n", encoding="utf-8")
    monkeypatch.setattr(manifests, "folder", lambda: tmp_path)
    manifests.load_all.cache_clear()
    try:
        problems = "\n".join(manifests.validate())
    finally:
        manifests.load_all.cache_clear()
    assert "requires 'nothing_like_this'" in problems
    assert "prod_safe needs read-only operations" in problems
    assert "needs a cleanup component" in problems
    assert "RTPE/nope.js does not resolve" in problems and "none.spec.ts does not resolve" in problems
    assert "e2e-mini#create_currency sends none of the component's operations" in problems
    assert "unknown_op.yaml: operations must be non-empty keys of specs/" in problems
