"""rtpe-qa security S5 (cross tenant): the other account never needs the user's approval (company-p, global-platform-qe and
smoke-test need it before every use, user decision 2026-11-28), and an account without a dataset is checked with the first
items of its own lists. Nothing here reaches a real service."""

from types import SimpleNamespace

from rtpe_qa import security
from rtpe_qa.http import Http
from rtpe_qa.target import resolve_target


def test_cross_tenant_reads_never_use_an_account_that_needs_approval():
    http = Http(dry_run=True)
    cd = resolve_target("qa2", suite="health", env={})
    other, _ = security.other_account_provider(cd, http, {})()
    assert other.service_account.name == "rtpe-ec"  # another tenant, no approval needed
    ec = resolve_target("qa2", suite="heavy", service_account="rtpe-ec", env={})
    assert security.other_account_provider(ec, http, {})()[0].service_account.name == "control-developers"
    qa1 = resolve_target("qa1", suite="health", env={})
    assert security.other_account_provider(qa1, http, {}) is None  # the EC accounts are qa2 only: S5 is skipped
    cfg = security.catalog.load("security")["cross_tenant"]
    assert not {"smoke-test", "company-p", "global-platform-qe"} & set(cfg["other_accounts"])


def test_an_account_without_a_dataset_is_checked_with_its_own_lists():
    target = resolve_target("qa2", suite="heavy", service_account="rtpe-ec", env={})
    answers = {"listDimensions": [{"name": "DIM-EKACE"}], "getAllIdAndNames": [{"name": "LOOK-QIRTD-1"}],
               "getAll_3": {"data": []}}

    class Client:
        def __init__(self):
            self.target = target

        def plan(self, service, op_id, **kw):
            return SimpleNamespace(op=op_id)

        def call(self, planned, max_chars=0):
            return SimpleNamespace(status=200, data=answers[planned.op])

    objects = security.cross_tenant_objects(Client(), security.catalog.load("security")["cross_tenant"])
    assert objects == [{"service": "dimension", "op": "getDimensionMetadata_1", "path": {"dimName": "DIM-EKACE"}},
                       {"service": "lookup", "op": "getTableMetadataByName", "path": {"table-name": "LOOK-QIRTD-1"}}]
