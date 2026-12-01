import json

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rtpe_qa import cli, coverage, openapi
from rtpe_qa.auth import TokenProvider
from rtpe_qa.generic import GenericClient
from rtpe_qa.http import Http
from rtpe_qa.protected import DataGuard, ProtectedDataError
from rtpe_qa.target import GuardError, resolve_target

TAG = "QA202611191200ABCD"


@pytest.fixture()
def key_path(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "privatekey.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(path)


def _client(suite="functional", realm="qa2", tag=TAG, handler=None, key_path=None, account=None):
    target = resolve_target(realm, suite=suite, service_account=account, env={})
    def default(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        return httpx.Response(200, json={"id": "11111111-1111-1111-1111-111111111111", "ok": True})
    http = Http(dry_run=False, transport=httpx.MockTransport(handler or default))
    return GenericClient(target, http, TokenProvider(target, http, dry_run=False, key_path=key_path), guard=DataGuard(tag) if tag else None)


def test_spec_index_is_complete_and_normalized():
    ops = openapi.load_operations()
    assert len(ops) == 519
    assert {o.service for o in ops} == {"conversion", "dimension", "evaluation", "lookup", "prontoui", "uom"}
    assert not [o for o in ops if o.path.startswith("/api/")]  # prontoui/uom /api prefix normalized
    assert openapi.match_concrete("prontoui", "GET", "/gateway/lookup").operation_id
    assert openapi.match_concrete("evaluation", "POST", "/method/name/PM3/values/batch/v2").operation_id == "getValuesV2"


def test_classification():
    assert openapi.classify(openapi.find("evaluation", "getValues")) == "read"
    assert openapi.classify(openapi.find("dimension", "searchAdvanced_2")) == "read"
    assert openapi.classify(openapi.find("dimension", "createDimension")) == "write"
    assert openapi.classify(openapi.find("lookup", "truncateTable")) == "delete"
    assert openapi.is_forbidden(openapi.find("lookup", "truncateTable"))
    assert openapi.is_disruptive(openapi.find("dimension", "upsertDimensionIndexV2_1"))
    with pytest.raises(KeyError, match="Similar"):
        openapi.find("dimension", "createDimensio")


def test_read_call_sends_bearer_and_url(key_path):
    seen = []
    def handler(request):
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        seen.append(request)
        return httpx.Response(200, json={"items": []})
    client = _client(suite="health", tag=None, handler=handler, key_path=key_path)
    planned = client.plan("lookup", "getTableByName", path={"table-name": "LOOKUP1"}) if any(
        o.operation_id == "getTableByName" for o in openapi.load_operations()
    ) else client.plan("dimension", "listDimensions") if False else None
    if planned is None:
        op = next(o for o in openapi.load_operations() if o.service == "lookup" and o.path == "/table/name/{table-name}" and o.method == "GET")
        planned = client.plan("lookup", op.operation_id, path={"table-name": "LOOKUP1"})
    result = client.call(planned)
    assert result.status == 200
    assert seen[0].url.path == "/api/table/name/LOOKUP1" and seen[0].headers["authorization"].startswith("Bearer ")


def test_unknown_and_missing_params_refused():
    client = _client(tag=None)
    with pytest.raises(GuardError, match="missing required"):
        client.plan("dimension", "createVersion")
    with pytest.raises(GuardError, match="unknown parameter"):
        client.plan("dimension", "createVersion", path={"nope": "x"})


def test_writes_need_tag_and_ownership():
    no_tag = _client(tag=None)
    with pytest.raises(GuardError, match="runs inside a recipe"):
        no_tag.plan("dimension", "createDimension", body={"name": f"{TAG}_D"})
    client = _client()
    client.plan("dimension", "createDimension", body={"name": f"{TAG}_D"})
    with pytest.raises(ProtectedDataError, match="cataloged dataset"):
        client.plan("dimension", "createDimension", body={"name": "DIM1"})
    with pytest.raises(ProtectedDataError, match="cannot prove"):
        client.plan("dimension", "createDimension", body={"description": "x"})
    # children of an owned object are fine, children of a dataset are not
    client.plan("dimension", "createDimensionNode_5", path={"dimName": f"{TAG}_D"}, body={"name": "1"})
    with pytest.raises(ProtectedDataError, match="cataloged dataset"):
        client.plan("dimension", "createDimensionNode_5", path={"dimName": "DIM1"}, body={"name": "1"})
    with pytest.raises(ProtectedDataError, match="not created by this run"):
        client.plan("dimension", "createDimensionNode_2", path={"dimID": "abc"}, body={"name": "1"})


def test_created_ids_become_owned(key_path):
    """Only a create call's own object counts: one object whose name carries this run's tag. Ids echoed by other writes,
    by list responses or by creates of objects without the tag never become deletable."""
    replies = {"/api/dimensions": {"id": "11111111-1111-1111-1111-111111111111", "name": f"{TAG}_D"},
               f"/api/dimensions/name/{TAG}_D/aspects": {"id": "22222222-2222-2222-2222-222222222222", "name": "L1"},
               f"/api/table/name/{TAG}_L": {"id": "33333333-3333-3333-3333-333333333333", "name": "LOOKUP1"},
               f"/api/dimensions/name/{TAG}_D/nodes/batch": [{"id": "44444444-4444-4444-4444-444444444444", "name": f"{TAG}_X"}]}

    def handler(request):
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        return httpx.Response(200, json=replies[request.url.path])

    client = _client(key_path=key_path, handler=handler)
    client.call(client.plan("dimension", "createDimension", body={"name": f"{TAG}_D"}))
    client.call(client.plan("dimension", "createAspect_1", path={"dimName": f"{TAG}_D"}, body={"name": "L1"}))
    client.call(client.plan("lookup", "updateTableMetadataByName", path={"table-name": f"{TAG}_L"}, body={"columns": []}))
    client.call(client.plan("dimension", "createDimensionNodesBatch_5", path={"dimName": f"{TAG}_D"}, body={"nodes": []}))
    assert client.owned_ids == {"11111111-1111-1111-1111-111111111111"}
    client.plan("dimension", "createDimensionNode_2", path={"dimID": "11111111-1111-1111-1111-111111111111"}, body={"name": "1"})
    with pytest.raises(ProtectedDataError, match="not returned by a create call of this run"):
        client.plan("lookup", "deleteTableMetadataByID", path={"table-id": "33333333-3333-3333-3333-333333333333"})


def test_a_reused_run_tag_only_reads():
    client = _client(tag=None)
    client.guard = DataGuard(TAG, reused=True)
    client.plan("dimension", "getDimensionMetadata_1", path={"dimName": f"{TAG}_D"})
    for kwargs in ({"body": {"name": f"{TAG}_D"}},):
        with pytest.raises(ProtectedDataError, match="not created by this run|passed in"):
            client.plan("dimension", "createDimension", **kwargs)
    with pytest.raises(ProtectedDataError, match="passed in"):
        client.plan("dimension", "deleteDimension_1", path={"dimName": f"{TAG}_D"})
    assert not DataGuard(TAG, reused=True).owns(f"{TAG}_D")


def test_bulk_disruptive_and_nonsafe_refused():
    client = _client()
    with pytest.raises(ProtectedDataError, match="bulk or tenant-wide"):
        client.plan("lookup", "truncateTableByName", path={"table-name": f"{TAG}_L"})
    with pytest.raises(GuardError, match="EC account"):
        client.plan("dimension", "upsertDimensionIndexV2_1", path={"dimName": f"{TAG}_D"}, body={})
    ec = _client(suite="heavy", account="rtpe-ec")
    ec.plan("dimension", "upsertDimensionIndexV2_1", path={"dimName": f"{TAG}_D"}, body={})
    health = _client(suite="health", tag=TAG)
    with pytest.raises(GuardError, match="health"):
        health.plan("dimension", "createDimension", body={"name": f"{TAG}_D"})


def test_dry_run_http_backstop():
    target = resolve_target("qa2", suite="functional", env={})
    http = Http(dry_run=True)
    client = GenericClient(target, http, TokenProvider(target, http, dry_run=True), guard=DataGuard(TAG))
    planned = client.plan("dimension", "createDimension", body={"name": f"{TAG}_D"})
    with pytest.raises(Exception, match="DRY_RUN"):
        client.call(planned)


def test_cli_ops_call_and_coverage(capsys):
    assert cli.main(["ops", "--service", "evaluation", "--kind", "read"], env={}) == 0
    assert "operations" in capsys.readouterr().out
    assert cli.main(["call", "--realm", "qa2", "dimension", "getDimensionMetadata_1", "--path", "dimName=DIM1"], env={}) == 0
    assert "Guards passed" in capsys.readouterr().out
    # call only reads: no writes or deletes, no way to claim ownership of an id or to reuse a tag
    assert cli.main(["call", "--realm", "qa2", "dimension", "createDimension", "--body", json.dumps({"name": f"{TAG}_D"})], env={}) == 2
    assert "only reads" in capsys.readouterr().err
    assert cli.main(["call", "--realm", "qa2", "dimension", "deleteDimension_1", "--path", f"dimName={TAG}_D"], env={}) == 2
    capsys.readouterr()
    for flag in (["--owned-id", "x"], ["--run-tag", TAG]):
        with pytest.raises(SystemExit):
            cli.main(["call", "--realm", "qa2", "dimension", "deleteDimension", "--path", "dimID=x", *flag], env={})
    capsys.readouterr()
    assert cli.main(["coverage"], env={}) == 0
    assert "TOTAL" in capsys.readouterr().out


def test_coverage_counts_components_and_scan(tmp_path):
    report = coverage.build_report()
    assert report["per_service"]["evaluation"]["component"] >= 8
    (tmp_path / "t.js").write_text("http.post(`${BASE}/dimensions/name/${dim}/nodes/batch`, body); http.get(`${BASE}/table`)")
    scanned = coverage.build_report(scan=tmp_path)
    assert scanned["per_service"]["dimension"]["scan"] >= 1


def test_body_with_quotes_stripped_by_powershell_gets_a_hint():
    from rtpe_qa.generic import parse_body

    with pytest.raises(GuardError, match="PowerShell"):
        parse_body("{batchItems:[]}", None)


# ----------------------------------------------------------------------------- media types, probes, renames (milestone 2)

def test_bodies_are_sent_with_the_spec_media_type(key_path):
    seen = []

    def handler(request):
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        seen.append((request.headers.get("content-type", ""), request.content.decode()))
        if request.url.path.endswith("/versions"):
            return httpx.Response(200, content=b"f8b2b49e-cf19-4fe3-94f1-7465821ac6a5", headers={"content-type": "application/json"})
        return httpx.Response(204)

    client = _client(suite="heavy", account="rtpe-ec", handler=handler, key_path=key_path)
    client.call(client.plan("dimension", "renameNode_11", path={"dimName": f"{TAG}_D", "nodeName": "N2"}, body="N2R"))
    client.call(client.plan("dimension", "upsertDimensionIndexV2_1", path={"dimName": f"{TAG}_D"}, body={}))
    client.call(client.plan("dimension", "batchRetrieveNodesByName_5", path={"dimName": f"{TAG}_D"}, body={"name": ["N1", "N2"]}))
    res = client.call(client.plan("dimension", "createVersion_1", path={"dimName": f"{TAG}_D"}))
    assert seen[0] == ("text/plain", "N2R")
    assert seen[1] == ("application/vnd.pros-v2.0+json", "{}")
    assert seen[2][0].startswith("application/x-www-form-urlencoded") and seen[2][1] == "name=N1&name=N2"
    assert res.data == "f8b2b49e-cf19-4fe3-94f1-7465821ac6a5"  # a bare id is returned as a string
    with pytest.raises(GuardError, match="plain text"):
        client.plan("dimension", "renameNode_11", path={"dimName": f"{TAG}_D", "nodeName": "N2"}, body={"name": "x"})


def test_pseudo_bodies_and_spec_examples():
    assert not openapi.find("dimension", "getUser").has_body  # the security principal is not a request body
    assert openapi.request_media(openapi.find("dimension", "upsertDimensionIndexV2_1")) == "application/vnd.pros-v2.0+json"
    assert openapi.request_examples(openapi.find("evaluation", "getDetailedFunctions"))["Example 1"] == ["SUM"]


def test_renames_and_updates_must_keep_the_run_tag():
    client = _client()
    client.plan("dimension", "renameDimension_1", path={"dimName": f"{TAG}_D"}, body=f"{TAG}_D_R1")
    with pytest.raises(ProtectedDataError, match="new name"):
        client.plan("dimension", "renameDimension_1", path={"dimName": f"{TAG}_D"}, body="DIM1")
    with pytest.raises(ProtectedDataError, match="new name"):
        client.plan("lookup", "updateTableMetadataByName", path={"table-name": f"{TAG}_L"}, body={"name": "LOOKUP1"})
    client.plan("dimension", "renameNode_11", path={"dimName": f"{TAG}_D", "nodeName": "N2"}, body="N2R")  # inside an own object


def test_security_probes_never_use_the_valid_token_and_stay_run_tagged():
    client = _client(suite="health")
    probe = client.plan("dimension", "deleteDimension_1", path={"dimName": f"{TAG}_SEC"}, probe=True)
    assert probe.probe and "probe" in probe.describe()
    with pytest.raises(GuardError, match="never sent with the operation's own valid token"):
        client.call(probe)
    with pytest.raises(GuardError, match="health"):  # a normal write in a health target stays refused
        client.plan("dimension", "deleteDimension_1", path={"dimName": f"{TAG}_SEC"})
    with pytest.raises(ProtectedDataError):  # probes only name the run's own objects
        client.plan("dimension", "deleteDimension_1", path={"dimName": "DIM1"}, probe=True)
    with pytest.raises(ProtectedDataError, match="bulk or tenant-wide"):
        client.plan("dimension", "upsertIndexv2", body={}, probe=True)


def test_probe_uuid_is_accepted_only_in_probes_of_the_same_run():
    import uuid

    from rtpe_qa.protected import probe_uuid

    pid = probe_uuid(TAG)
    assert uuid.UUID(pid).version == 5 and pid != probe_uuid("QA202611271200WXYZ")  # services issue v3/v4 ids
    client = _client(suite="health")
    client.plan("dimension", "deleteDimension", path={"dimID": pid}, probe=True)
    with pytest.raises(ProtectedDataError, match="not returned by a create call"):  # never for a real write
        _client().plan("dimension", "deleteDimension", path={"dimID": pid})
    with pytest.raises(ProtectedDataError, match="not returned by a create call"):  # nor another run's probe id
        client.plan("dimension", "deleteDimension", path={"dimID": probe_uuid("QA202611271200WXYZ")}, probe=True)
    reused = GenericClient(client.target, client.http, client.tokens, guard=DataGuard(TAG, reused=True))
    with pytest.raises(ProtectedDataError):
        reused.plan("dimension", "deleteDimension", path={"dimID": pid}, probe=True)


def test_smoke_only_realm_allows_small_agent_writes_but_no_probes_or_other_writers(key_path, monkeypatch):
    """User decision 2026-11-28: qa1 (it shares qa2's data) may be used to create and delete data with smoke tests; user
    decision 2026-12-01: load in qa1 is allowed (catalog/realms.yaml writes: smoke, load: all; rtpe_qa.pause). Writes
    stay smoke-size; a realm without load still refuses it."""
    from rtpe_qa import pause

    assert pause.mode("qa1s1") == "smoke" and pause.mode("staging") == "all" and pause.smoke_limit("qa1s1") == 100
    assert pause.load_mode("qa1s1") == "all" and pause.load_mode("staging") == "all"
    sent = []

    def handler(request):
        if request.url.path == "/api/login/oauth2/token":
            return httpx.Response(200, json={"access_token": "t" * 40, "expires_in": 7200})
        sent.append(request.method)
        return httpx.Response(201, json={"id": "11111111-1111-1111-1111-111111111111", "name": f"{TAG}_D"})

    qa1 = _client(realm="qa1", handler=handler, key_path=key_path)  # a functional (smoke-type) target
    assert qa1.call(qa1.plan("dimension", "createDimension", body={"name": f"{TAG}_D", "defaultLocale": "en"})).status == 201
    probe = qa1.plan("dimension", "createDimension", body={"name": f"{TAG}_SEC", "defaultLocale": "en"}, probe=True)
    with pytest.raises(GuardError, match="security probes on writes are not smoke tests"):
        qa1.call(probe, auth=None)
    assert sent == ["POST"]  # the probe was refused before anything was sent
    pause.check_load("qa1s1", "load sanity")  # allowed since 2026-12-01
    pause.check_write("qa1s1", "the fixture of a read load", suite="load")  # a few run-tagged objects, deleted after the load
    with pytest.raises(GuardError, match="only smoke tests write"):
        pause.check_write("qa1s1", "a mass create", suite="heavy")
    with pytest.raises(GuardError, match="only smoke tests write"):
        pause.check_external("qa1s1", "k6 scenario high-create", writes=True, long=False, smoke=False)
    pause.check_external("qa1s1", "k6 scenario smoke", writes=True, long=False, smoke=True)
    with pytest.raises(GuardError, match="above 100 items"):
        pause.check_sizes("qa1s1", "add_nodes", {"count": 500})
    pause.check_sizes("staging", "add_nodes", {"count": 50000})  # qa2: no smoke limit
    no_load = {"writes": "smoke", "writes_decision": "smoke tests only"}  # load defaults to none where writes is smoke
    monkeypatch.setattr(pause, "_info", lambda realm: no_load)
    assert pause.load_mode("x") == "none"
    with pytest.raises(GuardError, match="no load in x"):
        pause.check_load("x", "load sanity")
    with pytest.raises(GuardError, match="only smoke tests write"):
        pause.check_write("x", "the fixture of a read load", suite="load")
