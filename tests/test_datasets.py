from rtpe_qa import catalog
from rtpe_qa.components.lookup_probe import expand


def test_dataset1_is_used_only_up_to_lookup5_and_pm5():
    d1 = catalog.load("datasets")["datasets"]["dataset1"]
    assert expand(d1["lookup"]["lookups"]) == [f"LOOKUP{i}" for i in range(1, 6)]
    assert expand(d1["evaluation"]["pricing_methods"]) == [f"PM{i}" for i in range(1, 6)]
    assert d1["evaluation"]["max_num_lookups"] == 5
    assert expand(d1["lookup"]["not_present"]) == [f"LOOKUP{i}" for i in range(6, 11)]


def test_pipelines_catalog_maps_default_accounts():
    pipelines = catalog.load("pipelines")["pipelines"]
    assert pipelines["evaluation/qa-evaluation-perf-test.yaml"]["default_service_account"] == "global-platform-qe"
    assert pipelines["RTPE/qa-rtpe-data-operations.yaml"]["default_service_account"] == "control-developers"
