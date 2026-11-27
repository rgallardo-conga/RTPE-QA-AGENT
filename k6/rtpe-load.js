// Load template driven by the RTPE QA agent (rtpe-qa load). Read-only requests only: the agent builds the
// request list (TARGETS_FILE) through its guards and passes tokens through OS environment variables
// RTPE_TOKEN_<SERVICE> (never on the command line). Stages come from catalog/load-profiles.yaml.
import http from 'k6/http';
import { check } from 'k6';
import { Rate, Trend } from 'k6/metrics';

const TARGETS = JSON.parse(open(__ENV.TARGETS_FILE));
const STAGES = JSON.parse(__ENV.STAGES);
const START_RATE = Number(__ENV.START_RATE || 1);
const PRE_VUS = Number(__ENV.PRE_VUS || 10);
const MAX_VUS = Number(__ENV.MAX_VUS || 200);
const ABORT_ERROR_RATE = Number(__ENV.ABORT_ERROR_RATE || 0.05);
const P99_MS = Number(__ENV.P99_MS || 0);
const TAGS = { testid: __ENV.TESTID || 'rtpe-qa', realm: __ENV.REALM || '', profile: __ENV.PROFILE || '', workload: __ENV.WORKLOAD || '' };

const okRate = new Rate('rtpe_ok');
const perService = {};
for (const t of TARGETS) {
  if (!perService[t.service]) perService[t.service] = new Trend(`rtpe_${t.service}_duration`, true);
}

const thresholds = {
  http_req_failed: [{ threshold: `rate<${ABORT_ERROR_RATE}`, abortOnFail: true, delayAbortEval: '30s' }],
};
if (P99_MS > 0) thresholds['http_req_duration'] = [`p(99)<${P99_MS}`];

export const options = {
  scenarios: {
    load: {
      executor: 'ramping-arrival-rate',
      startRate: START_RATE,
      timeUnit: '1s',
      preAllocatedVUs: PRE_VUS,
      maxVUs: MAX_VUS,
      stages: STAGES,
    },
  },
  thresholds,
  tags: TAGS,
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
};

function token(service) {
  const value = __ENV[`RTPE_TOKEN_${service.toUpperCase()}`];
  if (!value) throw new Error(`No token for ${service}`);
  return value;
}

export default function () {
  const t = TARGETS[Math.floor(Math.random() * TARGETS.length)];
  const params = {
    headers: Object.assign({ Authorization: `Bearer ${token(t.service)}`, 'Content-Type': 'application/json' }, t.headers || {}),
    tags: { service: t.service, op: t.op },
    timeout: '60s',
  };
  const body = t.body === undefined || t.body === null ? null : JSON.stringify(t.body);
  const res = http.request(t.method, t.url, body, params);
  const ok = check(res, { 'status 2xx': (r) => r.status >= 200 && r.status < 300 });
  okRate.add(ok);
  perService[t.service].add(res.timings.duration);
}
