"""Lookup tools: a lookup table over levels of dimensions, its records (one per node key), reads and the delete.

A table needs, for each access-sequence entry, a dimension and a level that exist; records need the nodes of their keys
and the currency and unit of their values. Payloads are the ones lifecycle-lookup-* and e2e-mini verified live in qa2.
"""

from __future__ import annotations

from typing import Any

from .common import chunks, dataset_value, expect_values, must, names_from
from .core import Param, ToolContext, ToolError, ToolSpec

START, END = "2025-01-01T00:00:00", "2035-01-01T00:00:00"


def _access(p: dict[str, Any]) -> list[dict[str, Any]]:
    if p["access"]:
        entries = p["access"]
    elif p["dimension"] and p["level"]:
        entries = [{"dimension": p["dimension"], "level": p["level"]}]
    else:
        raise ToolError("create_lookup_table: give dimension and level, or access: [{dimension, level}, ...].")
    out = []
    for e in entries:
        if not isinstance(e, dict) or not e.get("dimension") or not e.get("level"):
            raise ToolError(f"create_lookup_table: each access entry needs dimension and level, got {e!r}.")
        out.append({"dimName": str(e["dimension"]), "aspectName": str(e["level"])})
    return out


def _create_lookup_table(ctx: ToolContext) -> None:
    p = ctx.params
    name = p["name"]
    columns = p["columns"] or [{"name": "col1", "dataType": "DECIMAL", "required": "true"}]
    body = {"name": name, "columns": columns, "accessSequence": [{"accessLevel": _access(p)}]}
    out = must(ctx, ctx.call("lookup.createTableMetadata", body=body, expect=(201,), retry_on=(400, 404), attempts=p["attempts"],
                             delay_s=3), "create lookup table")
    table_id = ctx.capture(out, "id", "table_id", required=False)
    ctx.created("lookup_table", name, out, id=table_id, cleanup=("delete_lookup_table", {"name": name}),
                delete={"call": "lookup.deleteTableMetadataByName", "path": {"table-name": name}})
    ctx.output("name", name)
    ctx.output("id", table_id)
    ctx.poll("lookup", "lookup.getTableMetadataByName", path={"table-name": name}, timeout_s=p["timeout_s"])
    if "prontoui" in p["wait_for"]:
        ctx.poll("prontoui", "prontoui.getLookupByName", path={"table-name": name}, timeout_s=p["timeout_s"], soft=True)


def _values(p: dict[str, Any], n: int) -> list[str]:
    if p["values"]:
        if len(p["values"]) != n:
            raise ToolError(f"load_lookup_records: {len(p['values'])} values for {n} keys.")
        return [str(v) for v in p["values"]]
    return [_num(p["value_start"] + i * p["value_step"]) for i in range(n)]


def _num(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else str(x)


def _load_lookup_records(ctx: ToolContext) -> None:
    p = ctx.params
    table = p["table"]
    rec = ctx.require("lookup_table", table)
    table_id = rec.get("id")
    if not table_id:
        raise ToolError(f"load_lookup_records: the ledger has no id for table {table}.")
    nodes = names_from(ctx, p["nodes"], p["count"], p["prefix"], p["start"])
    values = _values(p, len(nodes))
    currency = p["currency"] or dataset_value(ctx.client.target, "currency")
    if not currency:
        raise ToolError("load_lookup_records: no currency (pass one: a currency this session created, or the account "
                        "dataset's, used only as a value).")
    extra = [{"dimName": str(k["dimension"]), "nodeName": str(k["node"])} for k in p["extra_key"] or []]
    items = []
    for node, value in zip(nodes, values):
        items.append({"key": [{"dimName": p["dimension"], "nodeName": node}] + extra,
                      "records": [{"start": p["start_date"], "end": p["end_date"],
                                   "values": [{"name": p["column"], "value": value, "type": p["type"], "unit": p["unit"],
                                               "currency": currency, "perQuantity": 1}]}]})
    for n, batch in enumerate(chunks(items, p["batch_size"]), start=1):
        out = must(ctx, ctx.call("lookup.upsertMultipleScopeBatchRecords", path={"table-id": table_id, "columnSpec": "data"},
                                 body={"batch": batch}, expect=(200,), label=f"records_batch_{n}"), f"load records batch {n}")
        if not out.dry:
            failed = [b for b in (out.data or {}).get("batch") or [] if isinstance(b, dict) and b.get("error")]
            ctx.check(f"records_batch_{n}:no_item_errors", not failed, f"{len(failed)} item(s) with error" if failed else "")
        ctx.created("records", f"{table}/batch{n}", out, names=[i["key"][0]["nodeName"] for i in batch],
                    parent={"kind": "lookup_table", "name": table})
    ctx.output("table", table)
    ctx.output("count", len(items))
    ctx.output("currency", currency)
    ctx.output("values", dict(zip(nodes[:50], values[:50])))
    last = nodes[-1]
    ctx.poll("lookup", "lookup.retrieveRecord_2",
             path={"table-name": table, "columnSpec": f"data;{p['column']}", "scope": f"nameKey;{p['dimension']}={last}"},
             timeout_s=p["timeout_s"], label=f"record {last}")


def record_value(data: Any, column: str) -> Any:
    """The value of `column` in a retrieveRecord answer (searched in the body: {name: col1, value: ...})."""
    if isinstance(data, dict):
        if data.get("name") == column and "value" in data:
            return data["value"]
        for value in data.values():
            found = record_value(value, column)
            if found is not None:
                return found
    elif isinstance(data, list):
        for value in data:
            found = record_value(value, column)
            if found is not None:
                return found
    return None


def _retrieve_lookup_records(ctx: ToolContext) -> None:
    p = ctx.params
    nodes = [str(n) for n in p["nodes"]]
    expected = dict(zip(nodes, [str(v) for v in p["expected"]])) if p["expected"] else {}
    if expected and len(expected) != len(nodes):
        raise ToolError("retrieve_lookup_records: one expected value per node.")
    got: dict[str, Any] = {}
    for node in nodes:
        path = {"table-name": p["table"], "columnSpec": f"data;{p['column']}", "scope": f"nameKey;{p['dimension']}={node}"}
        if node in expected:
            out = ctx.poll("lookup", "lookup.retrieveRecord_2", path=path, timeout_s=p["timeout_s"], label=f"record {node}",
                           until=lambda o, n=node: o.status == 200 and str(record_value(o.data, p["column"])) == expected[n])
            if out is not None:
                got[node] = record_value(out.data, p["column"]) if out.status == 200 else f"HTTP {out.status}"
        else:
            out = ctx.call("lookup.retrieveRecord_2", path=path, expect=(200, 204), label=f"record {node}")
            if not out.dry:
                got[node] = record_value(out.data, p["column"]) if out.status == 200 else f"HTTP {out.status}"
    if ctx.live:
        ctx.output("values", got)
        if expected:
            expect_values(ctx, "record", got, expected)


def _delete_lookup_table(ctx: ToolContext) -> None:
    name = ctx.params["name"]
    ctx.require("lookup_table", name, delete=True)
    out = must(ctx, ctx.call("lookup.deleteTableMetadataByName", path={"table-name": name}, expect=(204,), once=True),
               "delete lookup table")
    gone = ctx.poll("lookup", "lookup.getTableMetadataByName", path={"table-name": name}, until=lambda o: o.status == 404,
                    timeout_s=ctx.params["timeout_s"], label="gone", soft=True)
    ctx.deleted("lookup_table", name, out, gone=None if not ctx.live else bool(gone and gone.ok))


TIMEOUT = Param("timeout_s", "number", "max seconds to wait until the change is visible (backoff 1, 2, 4... s)", 60.0, minimum=0, maximum=900)
SINGLE_DISABLED = "HVS-004047"  # verified-behavior lookup-single-record-updates-disabled


def _single_disabled(answer: Any) -> bool:
    """400 HVS-004047: single-record updates are not enabled for the table (an ApiResult or an Outcome)."""
    return answer.status == 400 and SINGLE_DISABLED in (answer.body or "")


def _loaded_keys(ctx: ToolContext, table: str) -> set[str]:
    ledger = ctx.session.ledger()
    return {n for r in ledger.creates() if r.get("kind") == "records" and (r.get("parent") or {}).get("name") == table
            for n in r.get("names") or []}


def _update_lookup_records(ctx: ToolContext) -> None:
    """New values for keys this session loaded: the batch upsert again (single-record updates are not enabled for these
    tenants), then read until each key holds its new value."""
    p = ctx.params
    table = p["table"]
    rec = ctx.require("lookup_table", table)
    nodes, values = [str(n) for n in p["nodes"]], [str(v) for v in p["values"]]
    if len(nodes) != len(values):
        raise ToolError("update_lookup_records: one value per node.")
    missing = sorted(set(nodes) - _loaded_keys(ctx, table))
    if missing:
        raise ToolError(f"update_lookup_records: {', '.join(missing)} were not loaded into {table} by this session.")
    currency = p["currency"] or dataset_value(ctx.client.target, "currency")
    batch = [{"key": [{"dimName": p["dimension"], "nodeName": n}],
              "records": [{"start": START, "end": END, "values": [{"name": p["column"], "value": v, "type": "DECIMAL",
                                                                  "unit": p["unit"], "currency": currency, "perQuantity": 1}]}]}
             for n, v in zip(nodes, values)]
    must(ctx, ctx.call("lookup.upsertMultipleScopeBatchRecords", path={"table-id": rec.get("id") or ctx.placeholder("table_id"),
                                                                     "columnSpec": "data"},
                       body={"batch": batch}, expect=(200,)), "update records")
    for node, value in zip(nodes, values):
        path = {"table-name": table, "columnSpec": f"data;{p['column']}", "scope": f"nameKey;{p['dimension']}={node}"}
        ctx.poll("lookup", "lookup.retrieveRecord_2", path=path, timeout_s=p["timeout_s"], label=f"record {node}",
                 until=lambda o, v=value: o.status == 200 and str(record_value(o.data, p["column"])) == v)
    ctx.output("updated", dict(zip(nodes, values)))


def _delete_lookup_records(ctx: ToolContext) -> None:
    """Single-record deletes of keys this session loaded (each sent once). For tenants without single-record updates the
    service answers 400 HVS-004047 and the record stays (the table delete removes it): reported as that documented
    behavior, not as a failure."""
    p = ctx.params
    table = p["table"]
    ctx.require("lookup_table", table)
    nodes = [str(n) for n in p["nodes"]]
    missing = sorted(set(nodes) - _loaded_keys(ctx, table))
    if missing:
        raise ToolError(f"delete_lookup_records: {', '.join(missing)} were not loaded into {table} by this session.")
    for node in nodes:
        path = {"table-name": table, "columnSpec": f"data;{p['column']}", "scope": f"nameKey;{p['dimension']}={node}"}
        out = ctx.call("lookup.deleteRecord_2", path=path, expect=(204,), once=True, label=f"delete:{node}",
                       known="lookup-single-record-updates-disabled", known_if=_single_disabled)
        if out.dry:
            continue
        disabled = _single_disabled(out)
        ctx.check(f"delete:{node}", out.ok or disabled, f"{out.status}" + (" single-record deletes are not enabled for this "
                  "tenant (lookup-single-record-updates-disabled): the record stays until the table is deleted" if disabled else ""))
        if out.ok:
            ctx.poll("lookup", "lookup.retrieveRecord_2", path=path, timeout_s=p["timeout_s"],
                     until=lambda o: o.status == 204, label=f"gone {node}", soft=True)


def _create_link(ctx: ToolContext) -> None:
    p = ctx.params
    name, table = p["name"], p["table"]
    rec = ctx.require("lookup_table", table)
    out = must(ctx, ctx.call("lookup.create", body={"name": name, "tableID": rec.get("id") or ctx.placeholder("table_id")},
                             expect=(201,)), "create link")
    link_id = ctx.capture(out, "id", "link_id", required=False)
    ctx.created("link", name, out, id=link_id, cleanup=("delete_link", {"name": name}),
                delete={"call": "lookup.deleteLinkByName", "path": {"linkName": name}})
    ctx.output("name", name)
    ctx.output("id", link_id)
    ctx.poll("lookup", "lookup.getLinkByName", path={"linkName": name}, timeout_s=p["timeout_s"],
             until=lambda o: o.status == 200 and (o.data or {}).get("tableID") == rec.get("id"))


def _delete_link(ctx: ToolContext) -> None:
    name = ctx.params["name"]
    ctx.require("link", name, delete=True)
    out = must(ctx, ctx.call("lookup.deleteLinkByName", path={"linkName": name}, expect=(204,), once=True), "delete link")
    gone = ctx.poll("lookup", "lookup.getLinkByName", path={"linkName": name}, until=lambda o: o.status == 404,
                    timeout_s=ctx.params["timeout_s"], label="gone", soft=True)
    ctx.deleted("link", name, out, gone=None if not ctx.live else bool(gone and gone.ok))


def _rename_lookup_table(ctx: ToolContext) -> None:
    """Rename a table this session created, by its id (the only rename route; text body). The new name keeps the run
    tag; the ledger follows it, so later tools and the cleanup use the new name."""
    p = ctx.params
    old, new = p["table"], p["new_name"]
    found = ctx.require("lookup_table", old)
    if new == old:
        raise ToolError("rename_lookup_table: the new name is the current one.")
    table_id = found.get("id")
    if not table_id:
        raise ToolError(f"rename_lookup_table: the ledger has no id for {old} (its create answered without one).")
    ctx.claim(new)
    must(ctx, ctx.call("lookup.renameTableMetadata", path={"table-id": table_id}, body=new, expect=(204,), retry_on=(409,),
                       attempts=p["attempts"], delay_s=3), f"rename {old} -> {new}")
    ctx.session.append({"type": "rename", "kind": "lookup_table", "name": old, "new": new, "tool": ctx.spec.name,
                        "invocation": ctx.invocation, "planned": not ctx.live})
    ctx.output("renamed", {old: new})
    ctx.poll("lookup", "lookup.getTableMetadataByName", path={"table-name": new}, timeout_s=p["timeout_s"], label=f"renamed {new}",
             until=lambda o: o.status == 200 and (o.data or {}).get("id") == table_id)


TOOLS_MORE = [
    ToolSpec("update_lookup_records", "lookup", "New values for keys this session loaded (batch upsert again), read until "
             "visible.",
             "write-own", (Param("table", "string", "table name (ledger)"), Param("dimension", "string", "dimension of the key"),
                           Param("nodes", "array", "node names (keys this session loaded)", items="string"),
                           Param("values", "array", "one new value per key", items="any"),
                           Param("column", "string", "column name", "col1"), Param("unit", "string", "unit", "Each"),
                           Param("currency", "string", "currency (default: the account dataset's, read-only)", None), TIMEOUT),
             _update_lookup_records, requires=("records",),
             operations=("lookup.upsertMultipleScopeBatchRecords", "lookup.retrieveRecord_2"), types=("e2e", "functional")),
    ToolSpec("delete_lookup_records", "lookup", "Single-record deletes of keys this session loaded (sent once); 400 "
             "HVS-004047 where single-record updates are not enabled (the record stays until the table delete).",
             "write-own", (Param("table", "string", "table name (ledger)"), Param("dimension", "string", "dimension of the key"),
                           Param("nodes", "array", "node names (keys this session loaded)", items="string"),
                           Param("column", "string", "column name", "col1"), TIMEOUT),
             _delete_lookup_records, requires=("records",), operations=("lookup.deleteRecord_2", "lookup.retrieveRecord_2"),
             types=("e2e", "functional"), notes="verified-behavior lookup-single-record-updates-disabled"),
    ToolSpec("create_link", "lookup", "Create a lookup link (run tag) to a table of this session; its delete is the cleanup.",
             "write-own", (Param("name", "string", "link name (must carry the run tag)", "${tag}_K"),
                           Param("table", "string", "table name (ledger)"), TIMEOUT),
             _create_link, requires=("lookup_table",), produces=("link",), cleanup="delete_link",
             operations=("lookup.create", "lookup.getLinkByName"), types=("e2e", "functional")),
    ToolSpec("delete_link", "lookup", "Delete a link this session created (sent once) and read until 404.",
             "write-own", (Param("name", "string", "link name (ledger)"), TIMEOUT),
             _delete_link, requires=("link",), operations=("lookup.deleteLinkByName", "lookup.getLinkByName"),
             types=("e2e", "functional")),
    ToolSpec("rename_lookup_table", "lookup", "Rename a lookup table this session created (by its id); the new name keeps "
             "the run tag and the ledger follows it.",
             "write-own", (Param("table", "string", "table name (ledger)"),
                           Param("new_name", "string", "new name (must carry the run tag)", "${tag}_LR"),
                           Param("attempts", "integer", "sends while the name is reserved (409)", 5, minimum=1, maximum=20),
                           TIMEOUT),
             _rename_lookup_table, requires=("lookup_table",),
             operations=("lookup.renameTableMetadata", "lookup.getTableMetadataByName"), types=("e2e", "functional")),
]

TOOLS = [
    ToolSpec("create_lookup_table", "lookup", "Create a lookup table (columns + access sequence over dimension levels).",
             "write-own", (Param("name", "string", "table name (must carry the run tag)", "${tag}_L"),
                           Param("dimension", "string", "dimension of a single-entry access sequence", None),
                           Param("level", "string", "level of that dimension", None),
                           Param("access", "array", "access sequence entries [{dimension, level}, ...] (instead of dimension/level)",
                                 None, items="object"),
                           Param("columns", "array", "columns [{name, dataType, required}] (default col1 DECIMAL)", None, items="object"),
                           Param("attempts", "integer", "sends while the lookup service does not see the new dimension yet (400/404)",
                                 5, minimum=1, maximum=20),
                           Param("wait_for", "array", "consumer services to wait for (prontoui)", [], items="string"), TIMEOUT),
             _create_lookup_table, requires=("dimension", "level"), produces=("lookup_table",), cleanup="delete_lookup_table",
             operations=("lookup.createTableMetadata", "lookup.getTableMetadataByName", "prontoui.getLookupByName"),
             component="create_lookup_table", types=("e2e", "functional")),
    ToolSpec("load_lookup_records", "lookup", "Load n records (one per node key) into a table of this session: values from "
             "a list or a start/step pattern, in a currency and unit.",
             "write-own", (Param("table", "string", "table name (ledger)"), Param("dimension", "string", "dimension of the key"),
                           Param("nodes", "array", "node names of the keys", None, items="string"),
                           Param("count", "integer", "or: how many keys <prefix><start..>", None, minimum=1, maximum=50000),
                           Param("prefix", "string", "node prefix with count", ""), Param("start", "integer", "first node number", 1),
                           Param("values", "array", "one value per key", None, items="any"),
                           Param("value_start", "number", "first value of the pattern", 10.0),
                           Param("value_step", "number", "step of the pattern", 10.0),
                           Param("column", "string", "column name", "col1"),
                           Param("type", "string", "value type", "DECIMAL"),
                           Param("currency", "string", "currency of the values (default: the account dataset's, read-only)", None),
                           Param("unit", "string", "unit of the values", "Each"),
                           Param("start_date", "string", "record start", START), Param("end_date", "string", "record end", END),
                           Param("extra_key", "array", "fixed key parts [{dimension, node}] for multi-dimension tables", None,
                                 items="object"),
                           Param("batch_size", "integer", "records per request", 100, minimum=1, maximum=1000), TIMEOUT),
             _load_lookup_records, requires=("lookup_table", "nodes", "currency"), produces=("records",),
             cleanup="delete_lookup_table",
             operations=("lookup.upsertMultipleScopeBatchRecords", "lookup.retrieveRecord_2"),
             component="load_lookup_records", types=("e2e", "functional")),
    ToolSpec("retrieve_lookup_records", "lookup", "Read the records of some keys (optionally until they hold the expected values).",
             "read", (Param("table", "string", "table name (any: reading datasets is fine)"),
                      Param("dimension", "string", "dimension of the key"),
                      Param("nodes", "array", "node names", items="string"), Param("column", "string", "column", "col1"),
                      Param("expected", "array", "expected value per node (polls until consistent)", None, items="any"), TIMEOUT),
             _retrieve_lookup_records, requires=("records",), operations=("lookup.retrieveRecord_2",),
             component="retrieve_lookup_record", types=("functional", "e2e")),
    ToolSpec("delete_lookup_table", "lookup", "Delete a lookup table this session created (its records go with it), sent once, "
             "and check it is gone.",
             "write-own", (Param("name", "string", "table name (ledger)"), TIMEOUT),
             _delete_lookup_table, requires=("lookup_table",),
             operations=("lookup.deleteTableMetadataByName", "lookup.getTableMetadataByName"),
             component="delete_lookup_table", types=("e2e", "functional")),
]

TOOLS += TOOLS_MORE
