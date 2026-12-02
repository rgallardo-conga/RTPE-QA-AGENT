"""Lookup tools: a lookup table over levels of dimensions, its records (one per node key), reads and the delete.

A table needs, for each access-sequence entry, a dimension and a level that exist; records need the nodes of their keys
and the currency and unit of their values. Payloads are the ones lifecycle-lookup-* and e2e-mini verified live in qa2.
"""

from __future__ import annotations

from typing import Any

from .common import chunks, dataset_value, expect_values, must, names_from
from .core import Param, ToolContext, ToolError, ToolFailure, ToolSpec

START, END = "2025-01-01T00:00:00", "2035-01-01T00:00:00"
BY = Param("by", "string", "address the table (and link) by its name or by its id (the id comes from the ledger, or is "
           "read once by the exact name)", "name", enum=("name", "id"))


def table_id(ctx: ToolContext, table: str, *, owned: bool) -> str:
    """The id of a table: from the ledger when this session created it; otherwise (owned=False, reads) read once by its
    exact name. A dry run plans with a placeholder."""
    rec = ctx.session.ledger().find("lookup_table", table, target=ctx.client.target)
    if rec and rec.get("id"):
        return str(rec["id"])
    if owned:
        ctx.require("lookup_table", table)
        raise ToolError(f"{ctx.spec.name}: the ledger has no id for table {table} (its create answered without one).")
    if not ctx.live:
        return ctx.placeholder("table_id")
    out = must(ctx, ctx.call("lookup.getTableMetadataByName", path={"table-name": table}, expect=(200,), label=f"id of {table}"),
               f"id of table {table}")
    found = out.data.get("id") if isinstance(out.data, dict) else None
    if not found:
        raise ToolFailure(f"{ctx.spec.name}: GET /table/name/{table} answered without an id.")
    return str(found)


def link_id(ctx: ToolContext, link: str, *, owned: bool) -> str:
    rec = ctx.session.ledger().find("link", link, target=ctx.client.target)
    if rec and rec.get("id"):
        return str(rec["id"])
    if owned:
        ctx.require("link", link)
        raise ToolError(f"{ctx.spec.name}: the ledger has no id for link {link} (its create answered without one).")
    if not ctx.live:
        return ctx.placeholder("link_id")
    out = must(ctx, ctx.call("lookup.getLinkByName", path={"linkName": link}, expect=(200,), label=f"id of {link}"),
               f"id of link {link}")
    found = out.data.get("id") if isinstance(out.data, dict) else None
    if not found:
        raise ToolFailure(f"{ctx.spec.name}: GET /link/name/{link} answered without an id.")
    return str(found)


def table_route(ctx: ToolContext, table: str, suffix: str, method: str = "GET", *, owned: bool = False) -> tuple[str, dict]:
    """(operation key, path) of a table route by name or by id (`by`). suffix: '' | '/cache' | '/read-consistency' |
    '/accessSequence'."""
    by_id = ctx.params.get("by") == "id"
    names = {("GET", ""): ("getTableMetadataByName", "getTableMetadataByID"),
             ("PUT", ""): ("updateTableMetadataByName", "updateTableMetadata"),
             ("DELETE", ""): ("deleteTableMetadataByName", "deleteTableMetadataByID"),
             ("GET", "/cache"): ("getCacheConfigurationForLookup", "getCacheConfigurationForLookupById"),
             ("GET", "/read-consistency"): ("getReadConsistencyConfigurationByName", "getReadConsistencyConfigurationById"),
             ("PUT", "/accessSequence"): ("updateTableMetadataAccessSequenceByName", "updateTableMetadataAccessSequence")}
    by_name_op, by_id_op = names[(method, suffix)]
    if by_id:
        return f"lookup.{by_id_op}", {"table-id": table_id(ctx, table, owned=owned)}
    return f"lookup.{by_name_op}", {"table-name": table}


def _access(p: dict[str, Any], tool: str = "create_lookup_table") -> list[dict[str, Any]]:
    if p["access"]:
        entries = p["access"]
    elif p["dimension"] and p["level"]:
        entries = [{"dimension": p["dimension"], "level": p["level"]}]
    else:
        raise ToolError(f"{tool}: give dimension and level, or access: [{{dimension, level}}, ...].")
    out = []
    for e in entries:
        if not isinstance(e, dict) or not e.get("dimension") or not e.get("level"):
            raise ToolError(f"{tool}: each access entry needs dimension and level, got {e!r}.")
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
    """Records into a table of this session, by its name or its id. mode batch: the multi-scope batch upsert; single_scope:
    one single-scope upsert per key (PUT .../scope/{scope}); create: the single-record create routes (one POST per key, or
    one batch POST), which answer 400 HVS-004047 where single-record updates are not enabled for the tenant (Control
    Developers: verified-behavior lookup-single-record-updates-disabled): reported as known, nothing is written."""
    p = ctx.params
    table = p["table"]
    ctx.require("lookup_table", table)
    nodes = names_from(ctx, p["nodes"], p["count"], p["prefix"], p["start"])
    values = _values(p, len(nodes))
    currency = p["currency"] or dataset_value(ctx.client.target, "currency", ctx.client, ctx.live)
    if not currency:
        raise ToolError("load_lookup_records: no currency (pass one: a currency this session created, or the account "
                        "dataset's, used only as a value).")
    extra = [{"dimName": str(k["dimension"]), "nodeName": str(k["node"])} for k in p["extra_key"] or []]
    anchor = {"table-id": table_id(ctx, table, owned=True)} if p["by"] == "id" else {"table-name": table}
    suffix = "" if p["by"] == "id" else "_1"

    def value_of(value: str) -> dict[str, Any]:
        return {"name": p["column"], "value": value, "type": p["type"], "unit": p["unit"], "currency": currency, "perQuantity": 1}

    def key_of(node: str) -> list[dict[str, str]]:
        return [{"dimName": p["dimension"], "nodeName": node}] + extra

    if p["mode"] == "create":
        _create_records(ctx, table, anchor, suffix, nodes, values, key_of, value_of)
        return
    if p["mode"] == "single_scope":
        for node, value in zip(nodes, values):
            scope = "nameKey;" + ";".join(f"{k['dimName']}={k['nodeName']}" for k in key_of(node))
            out = must(ctx, ctx.call(f"lookup.upsertSingleScopeBatchRecords{suffix}", path={**anchor, "columnSpec": "data", "scope": scope},
                                     body={"records": [{"start": p["start_date"], "end": p["end_date"], "values": [value_of(value)]}]},
                                     expect=(200,), retry_on=(400, 404), attempts=3, delay_s=3, label=f"record {node}"),
                       f"single-scope record {node}")
            ctx.created("records", f"{table}/scope:{node}", out, names=[node], parent={"kind": "lookup_table", "name": table})
    else:
        items = [{"key": key_of(node), "records": [{"start": p["start_date"], "end": p["end_date"], "values": [value_of(value)]}]}
                 for node, value in zip(nodes, values)]
        for n, batch in enumerate(chunks(items, p["batch_size"]), start=1):
            out = must(ctx, ctx.call(f"lookup.upsertMultipleScopeBatchRecords{suffix}", path={**anchor, "columnSpec": "data"},
                                     body={"batch": batch}, expect=(200,), label=f"records_batch_{n}"), f"load records batch {n}")
            if not out.dry:
                failed = [b for b in (out.data or {}).get("batch") or [] if isinstance(b, dict) and b.get("error")]
                ctx.check(f"records_batch_{n}:no_item_errors", not failed, f"{len(failed)} item(s) with error" if failed else "")
            ctx.created("records", f"{table}/batch{n}", out, names=[i["key"][0]["nodeName"] for i in batch],
                        parent={"kind": "lookup_table", "name": table})
    ctx.output("table", table)
    ctx.output("count", len(nodes))
    ctx.output("currency", currency)
    ctx.output("values", dict(zip(nodes[:50], values[:50])))
    last = nodes[-1]
    ctx.poll("lookup", "lookup.retrieveRecord_2",
             path={"table-name": table, "columnSpec": f"data;{p['column']}", "scope": f"nameKey;{p['dimension']}={last}"},
             timeout_s=p["timeout_s"], label=f"record {last}")


def _create_records(ctx: ToolContext, table: str, anchor: dict, suffix: str, nodes: list[str], values: list[str],
                    key_of, value_of) -> None:
    p = ctx.params
    known = {"known": "lookup-single-record-updates-disabled", "known_if": _single_disabled}
    if p["single"]:
        sent = [(node, ctx.call(f"lookup.createRecord{suffix}", path={**anchor, "columnSpec": "data"},
                                body={"start": p["start_date"], "end": p["end_date"], "key": key_of(node), "values": [value_of(value)]},
                                expect=(200, 201), label=f"create {node}", **known)) for node, value in zip(nodes, values)]
    else:
        body = {"records": [{"start": p["start_date"], "end": p["end_date"], "key": key_of(node), "values": [value_of(value)]}
                            for node, value in zip(nodes, values)]}
        out = ctx.call(f"lookup.createRecordBatch{suffix}", path={**anchor, "columnSpec": "data"}, body=body, expect=(200, 201),
                       label="create batch", **known)
        sent = [(",".join(nodes), out)]
    if sent[0][1].dry:
        return
    disabled = [label for label, out in sent if _single_disabled(out)]
    for label, out in sent:
        if _single_disabled(out):
            ctx.check(f"create:{label}", True, "KNOWN lookup-single-record-updates-disabled: 400 HVS-004047, single-record "
                      "creates are not enabled for this tenant; nothing is written")
        else:
            must(ctx, out, f"create record {label}")
            ctx.created("records", f"{table}/create:{label}", out, names=label.split(","), parent={"kind": "lookup_table", "name": table})
    ctx.output("refused_known", disabled)
    first = nodes[0]
    path = {"table-name": table, "columnSpec": f"data;{p['column']}", "scope": f"nameKey;{p['dimension']}={first}"}
    if disabled:  # refused: nothing written (an empty key stays empty: 204; a key this session loaded keeps its value)
        tried = str(values[0])
        if first in _loaded_keys(ctx, table):
            out = ctx.call("lookup.retrieveRecord_2", path=path, expect=(200,), label=f"value unchanged {first}")
            have = record_value(out.data, p["column"]) if out.status == 200 else None
            ctx.check("create:nothing_written", out.status == 200 and str(have) != tried,
                      f"GET {first} answered {out.status} with {have!r} (the refused create sent {tried!r})")
        else:
            out = ctx.call("lookup.retrieveRecord_2", path=path, expect=(204,), label=f"nothing written {first}")
            ctx.check("create:nothing_written", out.status == 204, f"GET {first} answered {out.status}")
    else:
        ctx.poll("lookup", "lookup.retrieveRecord_2", path=path, timeout_s=p["timeout_s"], label=f"record {first}")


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
    """Records of some keys, the table by its name or its id; access_level reads at that exact access level
    (retrieveExactRecord, e.g. 'exact;<dimension>=<level>')."""
    p = ctx.params
    nodes = [str(n) for n in p["nodes"]]
    expected = dict(zip(nodes, [str(v) for v in p["expected"]])) if p["expected"] else {}
    if expected and len(expected) != len(nodes):
        raise ToolError("retrieve_lookup_records: one expected value per node.")
    by_id = p["by"] == "id"
    anchor = {"table-id": table_id(ctx, p["table"], owned=False)} if by_id else {"table-name": p["table"]}
    if p["access_level"]:
        key = "lookup.retrieveExactRecord_1" if by_id else "lookup.retrieveExactRecord_2"
    else:
        key = "lookup.retrieveRecord_1" if by_id else "lookup.retrieveRecord_2"
    got: dict[str, Any] = {}
    for node in nodes:
        path = {**anchor, "columnSpec": f"data;{p['column']}", "scope": f"nameKey;{p['dimension']}={node}"}
        if p["access_level"]:
            path["accessLevel"] = p["access_level"]
        if node in expected:
            out = ctx.poll("lookup", key, path=path, timeout_s=p["timeout_s"], label=f"record {node}",
                           until=lambda o, n=node: o.status == 200 and str(record_value(o.data, p["column"])) == expected[n])
            if out is not None:
                got[node] = record_value(out.data, p["column"]) if out.status == 200 else f"HTTP {out.status}"
        else:
            out = ctx.call(key, path=path, expect=(200, 204), label=f"record {node}")
            if not out.dry:
                got[node] = record_value(out.data, p["column"]) if out.status == 200 else f"HTTP {out.status}"
    if ctx.live:
        ctx.output("values", got)
        if expected:
            expect_values(ctx, "record", got, expected)


def _delete_lookup_table(ctx: ToolContext) -> None:
    name = ctx.params["name"]
    ctx.require("lookup_table", name, delete=True)
    key, path = table_route(ctx, name, "", "DELETE", owned=True)
    out = must(ctx, ctx.call(key, path=path, expect=(204,), once=True), "delete lookup table")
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
    currency = p["currency"] or dataset_value(ctx.client.target, "currency", ctx.client, ctx.live)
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
        if p["by"] == "id":
            key, route = "lookup.deleteRecord_1", {**path, "table-id": table_id(ctx, table, owned=True)}
            route.pop("table-name")
        else:
            key, route = "lookup.deleteRecord_2", path
        out = ctx.call(key, path=route, expect=(204,), once=True, label=f"delete:{node}",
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
    if ctx.params["by"] == "id":
        key, path = "lookup.deleteLinkByID", {"linkID": link_id(ctx, name, owned=True)}
    else:
        key, path = "lookup.deleteLinkByName", {"linkName": name}
    out = must(ctx, ctx.call(key, path=path, expect=(204,), once=True), "delete link")
    gone = ctx.poll("lookup", "lookup.getLinkByName", path={"linkName": name}, until=lambda o: o.status == 404,
                    timeout_s=ctx.params["timeout_s"], label="gone", soft=True)
    ctx.deleted("link", name, out, gone=None if not ctx.live else bool(gone and gone.ok))


def _read_lookup_table(ctx: ToolContext) -> None:
    """A table's definition (by name or id) and its cache and read-consistency settings, or a link (by name or id). Any
    table or link: reading datasets is fine."""
    p = ctx.params
    if bool(p["table"]) == bool(p["link"]):
        raise ToolError("read_lookup_table: give table or link.")
    if p["link"]:
        if p["by"] == "id":
            key, path = "lookup.getLinkByID", {"linkID": link_id(ctx, p["link"], owned=False)}
        else:
            key, path = "lookup.getLinkByName", {"linkName": p["link"]}
        out = must(ctx, ctx.call(key, path=path, expect=tuple(p["expect_status"])), "read link")
        if not out.dry and isinstance(out.data, dict):
            ctx.output("link", {k: out.data.get(k) for k in ("id", "name", "tableID")})
        return
    key, path = table_route(ctx, p["table"], "")
    out = must(ctx, ctx.call(key, path=path, expect=tuple(p["expect_status"])), "read table")
    if not out.dry and isinstance(out.data, dict):
        ctx.output("id", out.data.get("id"))
        ctx.output("columns", [c.get("name") for c in out.data.get("columns") or [] if isinstance(c, dict)])
        ctx.output("access_sequence", len(out.data.get("accessSequence") or []))
    for what in p["config"] or []:
        k, pa = table_route(ctx, p["table"], {"cache": "/cache", "read-consistency": "/read-consistency"}[what])
        res = must(ctx, ctx.call(k, path=pa, expect=(200,), label=what), f"read {what}")
        if not res.dry:
            ctx.output(what, res.data if isinstance(res.data, (dict, list)) and len(str(res.data)) < 400 else type(res.data).__name__)


def _update_lookup_table(ctx: ToolContext) -> None:
    """A table of this session, by its name or its id: its definition (PUT: columns and access sequence; the name stays)
    or only its access sequence, then read until the change shows."""
    p = ctx.params
    table = p["table"]
    ctx.require("lookup_table", table)
    access = _access(p, ctx.spec.name)
    read_key, read_path = table_route(ctx, table, "")
    if p["what"] == "definition":
        columns = p["columns"] or [{"name": "col1", "dataType": "DECIMAL", "required": "true"},
                                   {"name": "note1", "dataType": "STRING", "required": "false"}]
        key, path = table_route(ctx, table, "", "PUT", owned=True)
        must(ctx, ctx.call(key, path=path, body={"name": table, "columns": columns, "accessSequence": [{"accessLevel": access}]},
                           expect=(200,)), "update table definition")
        want = [c["name"] for c in columns]
        ctx.poll("lookup", read_key, path=read_path, timeout_s=p["timeout_s"], label="columns",
                 until=lambda o: o.status == 200 and [c.get("name") for c in (o.data or {}).get("columns") or []] == want)
        ctx.output("columns", want)
    else:
        key, path = table_route(ctx, table, "/accessSequence", "PUT", owned=True)
        must(ctx, ctx.call(key, path=path, body=[{"accessLevel": access}], expect=(200,)), "update access sequence")
        ctx.poll("lookup", read_key, path=read_path, timeout_s=p["timeout_s"], label="access sequence",
                 until=lambda o: o.status == 200 and len((o.data or {}).get("accessSequence") or []) == 1)
        ctx.output("access_sequence", access)


def _update_link(ctx: ToolContext) -> None:
    """Point a link of this session to another table of this session (by the link's name or id), read until it shows."""
    p = ctx.params
    link, table = p["link"], p["table"]
    ctx.require("link", link)
    new_id = table_id(ctx, table, owned=True)
    if p["by"] == "id":
        lid = link_id(ctx, link, owned=True)
        key, read, path = "lookup.updateLinkByID", "lookup.getLinkByID", {"linkID": lid}
    else:
        key, read, path = "lookup.updateLinkByName", "lookup.getLinkByName", {"linkName": link}
    must(ctx, ctx.call(key, path=path, body={"tableID": new_id}, expect=(204,)), "point link")
    ctx.poll("lookup", read, path=path, timeout_s=p["timeout_s"], label="pointed",
             until=lambda o: o.status == 200 and (o.data or {}).get("tableID") == new_id)
    ctx.output("link", link)
    ctx.output("table_id", new_id)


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
    ToolSpec("delete_lookup_records", "lookup", "Single-record deletes of keys this session loaded (sent once), the table by "
             "its name or id; 400 HVS-004047 where single-record updates are not enabled (the record stays until the table "
             "delete).",
             "write-own", (Param("table", "string", "table name (ledger)"), Param("dimension", "string", "dimension of the key"),
                           Param("nodes", "array", "node names (keys this session loaded)", items="string"),
                           Param("column", "string", "column name", "col1"), BY, TIMEOUT),
             _delete_lookup_records, requires=("records",),
             operations=("lookup.deleteRecord_2", "lookup.deleteRecord_1", "lookup.retrieveRecord_2"),
             types=("e2e", "functional"), notes="verified-behavior lookup-single-record-updates-disabled"),
    ToolSpec("create_link", "lookup", "Create a lookup link (run tag) to a table of this session; its delete is the cleanup.",
             "write-own", (Param("name", "string", "link name (must carry the run tag)", "${tag}_K"),
                           Param("table", "string", "table name (ledger)"), TIMEOUT),
             _create_link, requires=("lookup_table",), produces=("link",), cleanup="delete_link",
             operations=("lookup.create", "lookup.getLinkByName"), types=("e2e", "functional")),
    ToolSpec("delete_link", "lookup", "Delete a link this session created (by its name or id, sent once) and read until 404.",
             "write-own", (Param("name", "string", "link name (ledger)"), BY, TIMEOUT),
             _delete_link, requires=("link",),
             operations=("lookup.deleteLinkByName", "lookup.deleteLinkByID", "lookup.getLinkByName"), types=("e2e", "functional")),
    ToolSpec("update_link", "lookup", "Point a link of this session to another table of this session (by the link's name or "
             "id) and read until it shows.",
             "write-own", (Param("link", "string", "link name (ledger)"), Param("table", "string", "the new target table (ledger)"),
                           BY, TIMEOUT),
             _update_link, requires=("link", "lookup_table"),
             operations=("lookup.updateLinkByName", "lookup.updateLinkByID", "lookup.getLinkByName", "lookup.getLinkByID"),
             types=("e2e", "functional")),
    ToolSpec("read_lookup_table", "lookup", "Read a table's definition (by name or id) with its cache and read-consistency "
             "settings, or a link (by name or id). Any table or link: reading is fine.",
             "read", (Param("table", "string", "table name", None), Param("link", "string", "or: link name", None), BY,
                      Param("config", "array", "settings to read with the table: cache, read-consistency",
                            ["cache", "read-consistency"], items="string"),
                      Param("expect_status", "array", "accepted statuses of the table or link read", [200], items="integer")),
             _read_lookup_table,
             operations=("lookup.getTableMetadataByName", "lookup.getTableMetadataByID", "lookup.getCacheConfigurationForLookup",
                         "lookup.getCacheConfigurationForLookupById", "lookup.getReadConsistencyConfigurationByName",
                         "lookup.getReadConsistencyConfigurationById", "lookup.getLinkByName", "lookup.getLinkByID"),
             types=("functional", "smoke", "e2e")),
    ToolSpec("update_lookup_table", "lookup", "Update a table of this session (by its name or id): its definition (columns "
             "and access sequence) or only its access sequence; read until the change shows.",
             "write-own", (Param("table", "string", "table name (ledger)"),
                           Param("what", "string", "definition or access_sequence", "definition",
                                 enum=("definition", "access_sequence")),
                           Param("dimension", "string", "dimension of a single-entry access sequence", None),
                           Param("level", "string", "level of that dimension", None),
                           Param("access", "array", "access sequence entries [{dimension, level}, ...]", None, items="object"),
                           Param("columns", "array", "columns [{name, dataType, required}] (default: col1 plus a STRING note1)",
                                 None, items="object"), BY, TIMEOUT),
             _update_lookup_table, requires=("lookup_table",),
             operations=("lookup.updateTableMetadataByName", "lookup.updateTableMetadata",
                         "lookup.updateTableMetadataAccessSequenceByName", "lookup.updateTableMetadataAccessSequence",
                         "lookup.getTableMetadataByName", "lookup.getTableMetadataByID"),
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
             "a list or a start/step pattern, in a currency and unit; the table by its id (default) or name; mode batch "
             "(multi-scope upsert), single_scope (one upsert per key) or create (single-record create routes: 400 "
             "HVS-004047 where they are not enabled, reported as known).",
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
                           Param("batch_size", "integer", "records per request", 100, minimum=1, maximum=1000),
                           Param("by", "string", "address the table by its id (ledger) or its name", "id", enum=("id", "name")),
                           Param("mode", "string", "batch, single_scope or create", "batch", enum=("batch", "single_scope", "create")),
                           Param("single", "boolean", "mode create: one POST per key (createRecord) instead of one batch", False),
                           TIMEOUT),
             _load_lookup_records, requires=("lookup_table", "nodes", "currency"), produces=("records",),
             cleanup="delete_lookup_table",
             operations=("lookup.upsertMultipleScopeBatchRecords", "lookup.upsertMultipleScopeBatchRecords_1",
                         "lookup.upsertSingleScopeBatchRecords", "lookup.upsertSingleScopeBatchRecords_1",
                         "lookup.createRecord", "lookup.createRecord_1", "lookup.createRecordBatch", "lookup.createRecordBatch_1",
                         "lookup.retrieveRecord_2"),
             component="load_lookup_records", types=("e2e", "functional"),
             notes="mode create: verified-behavior lookup-single-record-updates-disabled"),
    ToolSpec("retrieve_lookup_records", "lookup", "Read the records of some keys, the table by its name or id, optionally at "
             "an exact access level (optionally until they hold the expected values).",
             "read", (Param("table", "string", "table name (any: reading datasets is fine)"),
                      Param("dimension", "string", "dimension of the key"),
                      Param("nodes", "array", "node names", items="string"), Param("column", "string", "column", "col1"),
                      Param("expected", "array", "expected value per node (polls until consistent)", None, items="any"),
                      Param("access_level", "string", "read at this exact access level, e.g. exact;<dimension>=<level>", None),
                      BY, TIMEOUT),
             _retrieve_lookup_records, requires=("records",),
             operations=("lookup.retrieveRecord_2", "lookup.retrieveRecord_1", "lookup.retrieveExactRecord_2",
                         "lookup.retrieveExactRecord_1", "lookup.getTableMetadataByName"),
             component="retrieve_lookup_record", types=("functional", "e2e")),
    ToolSpec("delete_lookup_table", "lookup", "Delete a lookup table this session created (by its name or id; its records go "
             "with it), sent once, and check it is gone.",
             "write-own", (Param("name", "string", "table name (ledger)"), BY, TIMEOUT),
             _delete_lookup_table, requires=("lookup_table",),
             operations=("lookup.deleteTableMetadataByName", "lookup.deleteTableMetadataByID", "lookup.getTableMetadataByName"),
             component="delete_lookup_table", types=("e2e", "functional")),
]

TOOLS += TOOLS_MORE
