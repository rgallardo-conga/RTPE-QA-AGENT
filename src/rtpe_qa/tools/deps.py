"""Dependency resolver: plan_prerequisites(goal) -> the ordered tool chain that makes a goal runnable.

The graph comes from the tools themselves (`requires` -> the kinds that must exist; `produces` -> the kinds a tool leaves
behind). Writes build run-tagged fixtures (a mini dataset named with the session's tag); read-only goals reuse the
cataloged dataset of the account when it has one (datasets are read-only: read and evaluate, never write). The cleanup
order is the reverse of the creation order. Rules that shape the chain:
- a level is created with its dimension; parents (upper level) before children;
- a lookup table needs a dimension and a level per access-sequence entry; records need the nodes of their keys and a
  currency (an own currency where creating currencies is allowed, else the account dataset's, used only as a value);
- a pricing method needs every table its formulas read; an evaluation needs the method and keys that exist;
- product UoM needs the product dimension configured (tenant-wide: EC accounts only) and its units; on an EC account the
  configuration comes before the UoM category (RTPE-EC-2: without one the category create hangs).
"""

from __future__ import annotations

from typing import Any

from .core import ToolError
from .registry import get, tools

# kind -> the tool that produces it (first choice)
PRODUCER = {
    "dimension": "create_dimension", "level": "create_dimension", "nodes": "add_nodes", "hierarchy": "create_hierarchy",
    "lookup_table": "create_lookup_table", "records": "load_lookup_records", "currency": "upsert_currency",
    "conversion": "upsert_currency_pair", "pricing_method": "create_pricing_method",
    "product_dimension_setting": "configure_product_dimension", "uom_category": "create_uom_category",
    "uom_unit": "create_uom_units", "product_uom": "create_product_uoms",
    "link": "create_link", "attribute": "set_attributes", "dimension_index": "index_dimension", "user_data": "save_user_data",
    "label": "set_labels", "dimension_version": "create_dimension_version", "level_dataset": "map_level_dataset",
    "credential": "create_credential", "preprocessor": "create_preprocessor", "unit_category": "upsert_unit_category",
    "unit": "upsert_units", "unit_conversion": "upsert_unit_conversion", "attribute_value": "set_attributes",
}

# parameters of a run-tagged mini fixture, per tool (${tag} is the session's run tag)
FIXTURE = {
    "create_dimension": {"name": "${tag}_D", "levels": ["L1"]},
    "add_nodes": {"dimension": "${tag}_D", "level": "L1", "names": ["1", "2", "3"]},
    "create_hierarchy": {"dimension": "${tag}_D", "name": "${tag}_H", "levels": ["L1"]},
    "create_lookup_table": {"name": "${tag}_L", "dimension": "${tag}_D", "level": "L1"},
    "load_lookup_records": {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["1", "2", "3"], "values": [10, 20, 30]},
    "upsert_currency": {"codes": ["${tag}_C1", "${tag}_C2"]},
    "upsert_currency_pair": {"base": "${tag}_C1", "quotes": ["${tag}_C2"], "rates": ["1/2"]},
    "create_pricing_method": {"name": "${tag}_PM", "lookups": ["${tag}_L"]},
    "evaluate_price_items": {"method": "${tag}_PM", "dimension": "${tag}_D", "nodes": ["1", "2", "3"], "expected": [10, 20, 30]},
    "retrieve_lookup_records": {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["1", "2", "3"], "expected": [10, 20, 30]},
    "fetch_conversions": {"pairs": ["${tag}_C1/${tag}_C2"], "expected": {"${tag}_C1/${tag}_C2": "1/2"}},
    "read_dimension": {"name": "${tag}_D", "level": "L1", "node": "1"},
    "search_nodes": {"dimension": "${tag}_H", "level": "L1", "query": "1"},
    "read_pricing_method": {"name": "${tag}_PM"},
    "read_currency": {"code": "${tag}_C1"},
    "delete_dimension": {"name": "${tag}_D"}, "delete_lookup_table": {"name": "${tag}_L"},
    "delete_pricing_method": {"name": "${tag}_PM"}, "delete_hierarchy": {"dimension": "${tag}_D", "name": "${tag}_H"},
    "delete_currency": {"code": "${tag}_C1"}, "delete_conversion": {"base": "${tag}_C1", "quote": "${tag}_C2"},
    # product UoMs (EC accounts in qa2: the product dimension is tenant-wide, D2); node names are the product ids
    "configure_product_dimension": {"dimension": "${tag}_D", "probe_product": "1"},
    "create_uom_category": {"category": "${tag}_CAT", "base_uom": "${tag}_BASE"},
    "create_uom_units": {"category": "${tag}_CAT", "count": 2},
    "create_product_uoms": {"products": ["1", "2"], "source_uom": "${tag}_BASE", "target_uoms": ["${tag}_U1", "${tag}_U2"]},
    "update_product_uom": {"item": "1|${tag}_BASE|${tag}_U1", "factor": 5},
    "resolve_product_uoms": {"products": ["1", "2"], "expected": {"1|${tag}_BASE|${tag}_U1": 2, "2|${tag}_BASE|${tag}_U2": 3}},
    "search_products": {"q": "1", "expect_min": 1},
    "delete_product_uoms": {"items": ["1|${tag}_BASE|${tag}_U1", "1|${tag}_BASE|${tag}_U2", "2|${tag}_BASE|${tag}_U1",
                                      "2|${tag}_BASE|${tag}_U2"]},
    "delete_uom_units": {"codes": ["${tag}_U2"]},
    "delete_uom_category": {"category": "${tag}_CAT"},
    "restore_product_dimension": {"dimension": "${tag}_D", "previous": None},
    "rename_nodes": {"dimension": "${tag}_D", "level": "L1", "renames": {"3": "3R"}},
    "delete_nodes": {"dimension": "${tag}_D", "level": "L1", "names": ["3"]},
    "set_attributes": {"dimension": "${tag}_D", "level": "L1", "attribute": "A1", "values": {"1": 1, "2": 2}},
    "index_dimension": {"dimension": "${tag}_D", "level": "L1", "nodes": ["1"]},
    "delete_dimension_index": {"dimension": "${tag}_D"},
    "update_lookup_records": {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["1"], "values": [11]},
    "delete_lookup_records": {"table": "${tag}_L", "dimension": "${tag}_D", "nodes": ["1"]},
    "create_link": {"name": "${tag}_K", "table": "${tag}_L"}, "delete_link": {"name": "${tag}_K"},
    "update_pricing_method": {"name": "${tag}_PM", "formula": "100"},
    "bff_dimension": {"dimension": "${tag}_D", "node": "1", "wait_s": 60},
    "bff_evaluate_debug": {"method": "${tag}_PM", "dimension": "${tag}_D", "nodes": ["1", "2", "3"], "expected": [10, 20, 30]},
    "save_user_data": {"service": "prontoui", "name": "${tag}_UD", "value": "1"},
    "delete_user_data": {"service": "prontoui", "name": "${tag}_UD"},
    # dimension metadata (labels, level datasets, renames); versions are EC only and take the id create_dimension_version returns
    "set_labels": {"target": "dimension", "dimension": "${tag}_D", "labels": {"en": "${tag}_D", "es": "${tag} es"}},
    "delete_label": {"target": "dimension", "dimension": "${tag}_D", "locale": "es"},
    "create_dimension_version": {"dimension": "${tag}_D"},
    "map_level_dataset": {"dimension": "${tag}_D", "level": "L1", "dataset": "${tag}_DS"},
    "unmap_level_dataset": {"dimension": "${tag}_D", "level": "L1"},
    "rename_dimension": {"dimension": "${tag}_D", "new_name": "${tag}_DR"},
    "rename_lookup_table": {"table": "${tag}_L", "new_name": "${tag}_LR"},
    # levels, attribute definitions and values of the dimension (any route: by, address; a node without level: the
    # dimension-level routes)
    "delete_attribute_values": {"dimension": "${tag}_D", "level": "L1", "attribute": "A1", "nodes": ["1"]},
    "rename_attribute": {"dimension": "${tag}_D", "attribute": "A1", "new_name": "A1R"},
    "delete_attribute": {"dimension": "${tag}_D", "attribute": "A1"},
    "rename_level": {"dimension": "${tag}_D", "level": "L1", "new_name": "L1R"},
    "delete_level": {"dimension": "${tag}_D", "level": "L1"},
    # evaluation tenant configuration (EC accounts only)
    "create_credential": {"name": "${tag}_CR"}, "update_credential": {"name": "${tag}_CR"},
    "delete_credential": {"name": "${tag}_CR"},
    "create_preprocessor": {"method": "${tag}_PM"}, "update_preprocessor": {"method": "${tag}_PM"},
    "delete_preprocessor": {"method": "${tag}_PM"},
    # conversion units (company-p only: account gap of the other accounts; ask the user first)
    "upsert_unit_category": {"category": "${tag}_UC", "default_unit": "${tag}_UA"},
    "upsert_units": {"category": "${tag}_UC", "units": ["${tag}_UA", "${tag}_UB"]},
    "upsert_unit_conversion": {"origin": "${tag}_UA", "target": "${tag}_UB"},
    "fetch_unit_conversions": {"pairs": ["${tag}_UA/${tag}_UB"]},
    "delete_unit_conversion": {"origin": "${tag}_UA", "target": "${tag}_UB"},
    "delete_unit": {"unit": "${tag}_UB"}, "delete_unit_category": {"category": "${tag}_UC"},
    "read_units": {"category": "${tag}_UC", "unit": "${tag}_UA"},
    # route variants and new actions of 2026-12-01 (every eligible endpoint has a tool)
    "read_lookup_table": {"table": "${tag}_L", "by": "id"},
    "update_lookup_table": {"table": "${tag}_L", "what": "access_sequence", "dimension": "${tag}_D", "level": "L1"},
    "update_link": {"link": "${tag}_K", "table": "${tag}_L"},
    "rename_pricing_method": {"name": "${tag}_PM", "new_name": "${tag}_PM_R"},
    "read_evaluation_configuration": {},
    "scale_request": {},
    "update_uom": {"unit": "${tag}_U1", "factor": 3},
    "update_hierarchy_levels": {"name": "${tag}_H", "levels": ["L1"]},
    # currency codes: RTPE-EC in qa2 only; one permanent code per session (user decision 2026-11-30)
    "upsert_currency_code": {"currency": "${tag}_C1"},
}

# read-only goals against a cataloged dataset (catalog/datasets.yaml): never written
DATASET_READS = {
    "dataset1": {
        "evaluate_price_items": {"method": "PM3", "dimension": "DIM1", "nodes": ["7"],
                                 "extra_key": [{"dimension": f"DIM{d}", "node": "7"} for d in range(2, 6)], "expected": [21]},
        "retrieve_lookup_records": {"table": "LOOKUP1", "dimension": "DIM1", "nodes": ["7"]},
        "read_dimension": {"name": "DIM1", "level": "LEVEL5", "node": "7"},
        "read_pricing_method": {"name": "PM1"},
        "read_currency": {"code": "CURR1"},
        "fetch_conversions": {"pairs": ["CURR1/CURR2"]},
    },
    "companyp-default": {
        "read_dimension": {"name": "Product", "level": "SKU", "node": "PID10000"},
        "read_pricing_method": {"name": "EvaluationService-HighTraffic"},
        "read_currency": {"code": "USD"},
    },
}


def chain(goal: str) -> list[str]:
    """Tools in creation order that make `goal` (a tool or an object kind) runnable, `goal` last when it is a tool."""
    if goal in PRODUCER and goal not in tools():
        goal_tool = PRODUCER[goal]
    else:
        goal_tool = get(goal).name
    order: list[str] = []
    produced: set[str] = set()

    def need(tool_name: str, stack: tuple[str, ...]) -> None:
        if tool_name in stack:
            raise ToolError(f"dependency cycle: {' -> '.join(stack + (tool_name,))}")
        spec = get(tool_name)
        for kind in spec.requires:
            if kind in produced:
                continue
            producer = PRODUCER.get(kind)
            if producer is None:
                raise ToolError(f"{tool_name} requires {kind!r} and no tool produces it.")
            need(producer, stack + (tool_name,))
        if tool_name not in order:
            order.append(tool_name)
            produced.update(spec.produces)

    need(goal_tool, ())
    return order


def plan_prerequisites(goal: str, *, mode: str = "write", dataset: str | None = None, currency_allowed: bool = False,
                       dataset_currency: str | None = None) -> dict[str, Any]:
    """The ordered steps (tool + suggested parameters) for `goal`, and the cleanup order.
    mode=read with a dataset: reuse the cataloged dataset (no writes). mode=write: a run-tagged mini fixture.
    currency_allowed=False (the default, user decision 2026-11-27): records are priced in the dataset currency (a value
    only) and no currency is created."""
    goal_name = PRODUCER.get(goal, goal) if goal not in tools() else goal
    spec = get(goal_name)
    if mode == "read":
        reads = DATASET_READS.get(dataset or "", {})
        if spec.side_effect != "read":
            raise ToolError(f"{goal_name} writes: a read-only plan cannot run it (use mode=write: a run-tagged fixture).")
        if goal_name not in reads:
            raise ToolError(f"No read-only plan for {goal_name} on dataset {dataset or '-'} (known: "
                            f"{', '.join(f'{d}: {sorted(r)}' for d, r in DATASET_READS.items())}).")
        return {"goal": goal_name, "mode": "read", "dataset": dataset,
                "steps": [{"tool": goal_name, "params": reads[goal_name],
                           "why": f"cataloged dataset {dataset} (read-only: read and evaluate, never write)"}],
                "cleanup": []}
    names = chain(goal)
    steps = []
    for name in names:
        params = dict(FIXTURE.get(name, {}))
        why = "goal" if name == goal_name else f"produces {', '.join(get(name).produces) or '-'} for the next steps"
        if name == "upsert_currency" and not currency_allowed:
            steps.append({"tool": name, "skipped": True, "why": "creating currencies is restricted (user decision 2026-11-27; "
                          "catalog/approvals.yaml): the records use the account dataset's currency as a value"})
            continue
        if name == "load_lookup_records" and not currency_allowed:
            params["currency"] = dataset_currency or "<dataset currency>"
        steps.append({"tool": name, "params": params, "why": why})
    cleanup = []
    for step in reversed(steps):
        if step.get("skipped"):
            continue
        undo = get(step["tool"]).cleanup
        if undo and undo != step["tool"] and get(step["tool"]).side_effect != "read":
            entry = {"tool": undo, "params": FIXTURE.get(undo, {})}
            if entry not in cleanup and undo in ("delete_pricing_method", "delete_lookup_table", "delete_hierarchy",
                                                 "delete_dimension", "delete_conversion", "delete_currency",
                                                 "delete_product_uoms", "delete_uom_category", "restore_product_dimension",
                                                 "delete_credential", "delete_preprocessor", "delete_unit_conversion",
                                                 "delete_unit", "delete_unit_category") \
                    and step["tool"] in ("create_pricing_method", "create_lookup_table", "create_hierarchy", "create_dimension",
                                         "upsert_currency_pair", "upsert_currency", "create_product_uoms",
                                         "create_uom_category", "configure_product_dimension", "create_credential",
                                         "create_preprocessor", "upsert_unit_conversion", "upsert_units",
                                         "upsert_unit_category"):
                cleanup.append(entry)
    return {"goal": goal_name, "mode": "write", "steps": steps, "cleanup": cleanup,
            "note": "session close runs the cleanup from the ledger in this order (reverse creation order)"}
