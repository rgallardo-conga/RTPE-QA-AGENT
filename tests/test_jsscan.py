"""Static route scanner (rtpe_qa.jsscan) and the suite inventory snapshot. No network, no JavaScript executed."""

import json
from pathlib import Path

from rtpe_qa import inventory, jsscan, openapi

HELPER = """
import http from 'k6/http';
export const NAMESPACE = __ENV.NAMESPACE || 'PODPPS';
const BASE = 'unused';
export function getUrlService(service, namespace) { return `https://${service}.${__ENV.REALM}.x.com/api`; }
export function createDim(name) {
  const url = `${getUrlService('dimension', NAMESPACE)}/dimensions`;
  return http.post(url, JSON.stringify({ name }));
}
export function readRecord(table, node) {
  const url = `${getUrlService('lookup', NAMESPACE)}/table/name/${table}/data;col1/nameKey;DIM1=${node}`;
  return http.get(url);
}
export function evaluate(pm, version) {
  const url = `${getUrlService('evaluation', NAMESPACE)}/method/name/${pm}/values/batch${version === 'v2' ? `/${version}` : ''}`;
  return http.post(url, '{}');
}
export function dropDim(name) {
  return http.del(`${getUrlService('dimension', NAMESPACE)}/dimensions/name/${name}`);
}
export function neverCalled() {
  return http.del(`${getUrlService('lookup', NAMESPACE)}/table/name/${'x'}`);
}
export function notInSpecs() {
  return http.put(`${getUrlService('conversion', NAMESPACE)}/configure/currency/bridge`, '{}');
}
"""

ENTRY = """
import { createDim, readRecord, evaluate, dropDim, notInSpecs } from './helper.js';
let PRIVATE_KEY = __ENV.PRIVATE_KEY || 'C:/somewhere/key.pem';
PRIVATE_KEY = open(PRIVATE_KEY);
const SA = __ENV.SERVICE_ACCOUNT_ID || '6d5d4823-43b5-47d7-b17e-0623d99f38a2';
export const options = { scenarios: { a: { executor: 'constant-arrival-rate' } },
  thresholds: { http_req_duration: ['p(95)<=700'] } };
export function setup() { createDim('D'); }
export default function () { readRecord('T', 7); evaluate('PM1', __ENV.VERSION); notInSpecs(); }
export function teardown() { dropDim('D'); }
"""


def _write(folder: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def test_entry_reaches_only_the_functions_it_calls(tmp_path):
    _write(tmp_path, {"helper.js": HELPER, "flow/entry.js": ENTRY.replace("./helper.js", "../helper.js")})
    facts = jsscan.scan_entry(tmp_path / "flow" / "entry.js", tmp_path).as_dict()
    assert facts["ops"] == ["dimension.createDimension", "dimension.deleteDimension_1", "evaluation.getValues",
                            "evaluation.getValuesV2", "lookup.retrieveRecord_2"]
    assert facts["teardown_ops"] == ["dimension.deleteDimension_1"]
    assert facts["unmatched"] == ["PUT conversion /configure/currency/bridge"]
    assert "lookup.deleteTableMetadataByName" not in facts["ops"]  # neverCalled() is not reached
    assert {"NAMESPACE", "PRIVATE_KEY", "SERVICE_ACCOUNT_ID", "VERSION", "REALM"} <= set(facts["env"])
    assert facts["key_from_env"] == ["PRIVATE_KEY"]
    assert facts["accounts"] == {"6d5d4823-43b5-47d7-b17e-0623d99f38a2": "default"}
    assert facts["executors"] == ["constant-arrival-rate"] and facts["latency_thresholds"] is True
    assert jsscan.is_entry(tmp_path / "flow" / "entry.js") and not jsscan.is_entry(tmp_path / "helper.js")


def test_json_config_base_url_is_resolved_and_no_value_is_kept(tmp_path):
    token = "secret-token-value-123"
    _write(tmp_path, {
        "cfg.json": json.dumps({"token": token, "baseUrl": "https://evaluation.staging.proscloud.com/api/method/name", "pm": "PM_1"}),
        "run.js": """
import http from 'k6/http';
const config = JSON.parse(open('./cfg.json'));
const evaluationToken = __ENV.TOKEN || config.token;
const base = config.baseUrl.replace('staging', __ENV.REALM);
const url = `${base}/${config.pm}/values`;
export default function () { http.post(`${url}/batch`, '{}', { headers: { Authorization: `Bearer ${evaluationToken}` } }); }
""",
    })
    facts = jsscan.scan_entry(tmp_path / "run.js", tmp_path).as_dict()
    assert facts["ops"] == ["evaluation.getValues"]
    assert facts["fixed_hosts"] == ["evaluation.staging.proscloud.com"]
    assert "TOKEN" in facts["env"] and facts["opens"] == ["./cfg.json"]
    assert token not in json.dumps(facts)


def test_typescript_helpers_endpoint_tables_and_request_objects(tmp_path):
    _write(tmp_path, {
        "helpers/lookup.ts": """
import { APIRequestContext } from '@playwright/test';
export async function createLookup(name: string, request: APIRequestContext): Promise<{ id?: string }> {
    const url = `${getUrlService('lookup', ns, cloud, realm)}/table`;
    return request.post(url, { data: '{}' });
}
export async function readByName(name: string, request: APIRequestContext) {
    const url = `${getUrlService('rtpe', ns, cloud, realm)}/gateway/lookup/name/${name}`;
    return request.get(url);
}
""",
        "tests/read.spec.ts": "import { readByName } from '../helpers/lookup';\ntest('x', async ({ request }) => { await readByName('L', request); });\n",
        "health.js": """
import http from 'k6/http';
const SPECS = [{ service: 'dimension', endpoints: [{ path: '/dimensions' }] },
               { service: 'uom', endpoints: [{ path: '/pop/uom/unit' }, { path: '/pop/uom/category' }] }];
export default function () { for (const step of plan()) { http.get(step.url); } }
""",
        "plan.js": """
import http from 'k6/http';
export default function () {
  const steps = [{ method: 'DELETE', url: `${dimensionBase}/dimensions/name/${dim}` }, { method: 'SLEEP', url: '-' }];
  http.batch([['GET', `${lookupBase}/table/name/${t}`, null, {}]]);
}
""",
    })
    spec = jsscan.scan_entry(tmp_path / "tests" / "read.spec.ts", tmp_path).as_dict()
    assert spec["ops"] == ["prontoui.getLookupByName"]  # createLookup's body is parsed despite the return type braces
    health = jsscan.scan_entry(tmp_path / "health.js", tmp_path).as_dict()
    assert health["ops"] == ["dimension.listDimensions", "uom.GetUom", "uom.GetUomCategory"]
    planned = jsscan.scan_entry(tmp_path / "plan.js", tmp_path).as_dict()
    assert planned["ops"] == ["dimension.deleteDimension_1", "lookup.getTableMetadataByName"]


def test_mask_keeps_offsets_and_hides_strings_comments_and_regexes():
    src = "const a = '{'; // }\nconst r = /[}]/g; const t = `x${ {b: 1}.b }y`; function f() { return 1; }\n"
    code, skel = jsscan.mask(src)
    assert len(code) == len(skel) == len(src)
    assert "//" not in code and "{" not in skel[:14]
    assert jsscan.match_close(skel, skel.index("{", skel.index("function"))) == src.rindex("}")


def test_snapshot_is_complete_and_matches_the_specs():
    snap = inventory.snapshot()
    known = {o.key for o in openapi.load_operations()}
    assert set(snap["suites"]) == {"k6_legacy", "k6_modern", "playwright"}
    for suite, entries in snap["suites"].items():
        assert entries, suite
        for name, facts in entries.items():
            assert set(facts.get("ops", [])) <= known, (suite, name)
    modern = snap["suites"]["k6_modern"]
    assert len(modern["scenarios/read-only/service-health-check.js"]["ops"]) == 22  # same 22 GETs as `rtpe-qa health`
    assert "PRIVATE_KEY" in snap["suites"]["k6_legacy"]["RTPE/create-rtpe-data.js"]["key_from_env"]
