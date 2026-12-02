// Load template driven by the RTPE QA agent (rtpe-qa load). Read-only requests only: the agent plans every request
// through its guards and writes the endpoint list to TARGETS_FILE (no tokens inside). Tokens come from the OS
// environment (RTPE_TOKEN_<SERVICE>), never from the command line. Rates are whole requests per TIME_UNIT: k6 only
// accepts integers, so the agent passes requests per minute (TIME_UNIT=1m). Endpoints are taken in turn (round-robin over
// the scenario's iterations, which are numbered across all VUs), so every endpoint gets the same share of the rate even
// at 1 rps; a request variant is picked at random. Every endpoint has its own metrics
// (rtpe_op_<service>_<operationId>_ms / _ok) and so does every stage (rtpe_stage_<n>_ms / _ok): p95/p99 and the rate
// of expected answers come out per endpoint and per stage in the summary export. An endpoint's expected answers are
// its `accept` list (2xx, or a documented error of a negative endpoint): anything else is unexpected. rtpe_http_5xx counts
// the 5xx answers client-side (every request adds 0 or 1, so the metric is always in the summary), because the services'
// own 5xx counters do not see every mapped error.
import http from 'k6/http';
import exec from 'k6/execution';
import { check } from 'k6';
import { SharedArray } from 'k6/data';
import { Counter, Rate, Trend } from 'k6/metrics';

const ENDPOINTS = new SharedArray('endpoints', () => JSON.parse(open(__ENV.TARGETS_FILE)));
const STAGES = JSON.parse(__ENV.STAGES);
const START_RATE = Number(__ENV.START_RATE || 1);
const TIME_UNIT = __ENV.TIME_UNIT || '1s';
const PRE_VUS = Number(__ENV.PRE_VUS || 10);
const MAX_VUS = Number(__ENV.MAX_VUS || 200);
const ABORT_ERROR_RATE = Number(__ENV.ABORT_ERROR_RATE || 0.05);
const P99_MS = Number(__ENV.P99_MS || 0);
const TAGS = { testid: __ENV.TESTID || 'rtpe-qa', realm: __ENV.REALM || '', profile: __ENV.PROFILE || '', workload: __ENV.WORKLOAD || '' };

const okRate = new Rate('rtpe_ok');
const http5xx = new Counter('rtpe_http_5xx');
const perService = {};
const perOp = {};
const callbacks = {};
for (let i = 0; i < ENDPOINTS.length; i++) {
  const e = ENDPOINTS[i];
  if (!perService[e.service]) perService[e.service] = new Trend(`rtpe_${e.service}_duration`, true);
  perOp[e.key] = { ms: new Trend(`rtpe_op_${e.metric}_ms`, true), ok: new Rate(`rtpe_op_${e.metric}_ok`) };
  callbacks[e.key] = http.expectedStatuses(...e.accept.map((a) => (Array.isArray(a) ? { min: a[0], max: a[1] } : a)));
}

function seconds(duration) {
  const m = /^(\d+)(s|m|h)$/.exec(duration);
  return Number(m[1]) * { s: 1, m: 60, h: 3600 }[m[2]];
}
const stageEnds = [];
let elapsed = 0;
for (const s of STAGES) {
  elapsed += seconds(s.duration) * 1000;
  stageEnds.push(elapsed);
}
const perStage = STAGES.map((_, i) => ({ ms: new Trend(`rtpe_stage_${i + 1}_ms`, true), ok: new Rate(`rtpe_stage_${i + 1}_ok`) }));

function stageIndex() {
  const t = exec.instance.currentTestRunDuration;
  for (let i = 0; i < stageEnds.length; i++) if (t < stageEnds[i]) return i;
  return stageEnds.length - 1;
}

function accepted(e, status) {
  return e.accept.some((a) => (Array.isArray(a) ? status >= a[0] && status <= a[1] : status === a));
}

const thresholds = { rtpe_ok: [{ threshold: `rate>${1 - ABORT_ERROR_RATE}`, abortOnFail: true, delayAbortEval: '30s' }] };
if (P99_MS > 0) thresholds.http_req_duration = [`p(99)<${P99_MS}`];

export const options = {
  scenarios: {
    load: {
      executor: 'ramping-arrival-rate',
      startRate: START_RATE,
      timeUnit: TIME_UNIT,
      preAllocatedVUs: PRE_VUS,
      maxVUs: MAX_VUS,
      stages: STAGES,
    },
  },
  thresholds,
  tags: TAGS,
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max', 'count'],
};

function token(service) {
  const value = __ENV[`RTPE_TOKEN_${service.toUpperCase()}`];
  if (!value) throw new Error(`No token for ${service}`);
  return value;
}

export default function () {
  const e = ENDPOINTS[exec.scenario.iterationInTest % ENDPOINTS.length];
  const v = e.variants[Math.floor(Math.random() * e.variants.length)];
  // Accept-Encoding as browsers and the agent's own client send it (k6 decompresses the answer): without it a tenant's
  // big lists travel uncompressed (conversion listUom, Control Developers 2026-11-30: 3.56 MB in 4.2 s vs 0.23 MB in 1.2 s)
  // Security probe markers (rtpe-qa route-check --auth): noauth sends no Authorization header; token_service sends the
  // valid token issued for another service; a variant's own Authorization header (a malformed or unsigned value) wins.
  const auth = v.noauth ? {} : { Authorization: `Bearer ${token(v.token_service || e.service)}` };
  const params = {
    headers: Object.assign(auth, { 'Accept-Encoding': 'gzip, deflate' }, v.headers || {}),
    tags: { service: e.service, op: e.op, source: e.source },
    timeout: '60s',
    responseCallback: callbacks[e.key],
  };
  const res = http.request(e.method, v.url, v.body === undefined ? null : v.body, params);
  const ok = accepted(e, res.status);
  check(res, { 'expected answer': () => ok });
  okRate.add(ok);
  http5xx.add(res.status >= 500 ? 1 : 0);
  perService[e.service].add(res.timings.duration);
  perOp[e.key].ms.add(res.timings.duration);
  perOp[e.key].ok.add(ok);
  const stage = perStage[stageIndex()];
  stage.ms.add(res.timings.duration);
  stage.ok.add(ok);
}