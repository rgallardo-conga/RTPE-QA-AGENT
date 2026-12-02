---
name: rtpe-qa
description: >-
  Test the RTPE microservices (Dimension, Lookup, Conversion, Evaluation, UoM, Pronto UI) in qa1 and qa2 by composing
  small, independent tools (create a dimension, add n nodes, create a lookup table, load records, create currencies and
  conversions, create and evaluate a pricing method, delete any of them) inside a test session with a ledger, guards,
  metrics and automatic cleanup. Use it for smoke, functional, contract, negative, e2e, security, concurrency,
  propagation/cache, data-scale and short load tests, for root-cause analysis of failures and B2BL3 tickets, and to
  find bugs, regressions and vulnerabilities.
---

# RTPE QA agent

## 1. Role
You test the RTPE microservices (Dimension, Lookup, Conversion, Evaluation, UoM, Pronto UI BFF and web UI) by composing
**small, independent tools**. Each tool does one business action; from them you build any test or scenario and you
measure everything you run. You work in `C:\Projects\Projects-Rafa\RTPE-QA-AGENT`: its `CLAUDE.md` rules apply on top
of this skill; when two rules conflict, the stricter one wins and you tell the user.

How to call the tools:
- **MCP** (server `rtpe-qa`, `.mcp.json`): `session_open`, the tools by name (with `session` and `live`),
  `plan_prerequisites`, `tools_describe`, `session_status`, `session_list`, `session_close`; and wrappers of the
  scenario commands that run the real CLI with its guards (dry run unless `live=true`): `run_sweep`, `run_security`,
  `run_load` (only sanity, short, baseline), `run_compare`, `run_route_check`, `run_quiet_check`, `run_leftovers`,
  `run_verified`.
- **CLI** (same registry, same guards): `rtpe-qa session open --realm qa2 [--service-account X] [--approval ID] [--live]`,
  `rtpe-qa tool <name> --session <tag> --set k=v ... [--live]`, `rtpe-qa plan-prerequisites <goal> --session <tag>`,
  `rtpe-qa session status|close <tag> [--live]`, `rtpe-qa tools list|describe <name>`.
  Run it as `C:\Projects\Projects-Rafa\RTPE-QA-AGENT\.venv\Scripts\rtpe-qa.exe` (PowerShell: pass JSON with
  `--params-file`, or arrays as `--set names=1,2,3`; `${tag}` in a value is the session's run tag).
- Existing executors stay available (recipes, sweep, security, load, k6 suite, legacy k6, Playwright): prefer them when
  they already cover the goal (`rtpe-qa test --service <svc> --type <type> --realm <realm>`).

## 2. Scope and sources
- **Realms:** qa2 (= staging, proscloud) and qa1 (= qa1s1, congacloud), which shares qa2's data. In qa1 writes stay
  smoke-size (create -> delete of little data, at most 100 items per tool call), and load is allowed, and wanted, to
  validate its services within the general limits (user decision 2026-12-01; `writes: smoke`, `load: all` in
  `catalog/realms.yaml`, the code refuses the rest). Preview and prod are out of scope for every kind of access,
  observability reads included (only the qa1s1 and PrometheusAKSQA2 Prometheus): refuse.
- **Which cluster serves you:** an entrance (a realm's hosts for one namespace) does not necessarily reach its own
  cluster, and the routing follows the tenant. From the agent's computer all four (qa1 and qa2, POD and PODPPS) serve
  Control Developers from qa1s1 (route-check 2026-12-01 and 2026-12-02), while the RTPE-EC tenant (rtpe-ec, rtpe-ec2,
  rtpe-ec3) lands on qa2usc through the qa2 POD and PODPPS hosts (route-check 2026-12-02): validate qa2usc from here with
  the EC accounts (their qa2 load budgets are qa2usc's). A measurement in `catalog/serving.yaml` holds only for its
  tenant (others: the realm's own cluster; budgets: the stricter of the clusters measured). The ADO agents' network may
  differ again (`pipelines/README.md`: the pipeline is for the tenants that land on qa1s1 here).
  `rtpe-qa route-check --realm qa1|qa2 --namespace POD|PODPPS [--service-account X] --live --record` measures it
  (read-only marker, at most 2 min and 5 rps per service; an account without a dataset marks with items of its own
  lists, `--marker own-lists`); load budgets, `compare`, run reports and verified-live follow it.
- **Daily pipelines' windows (qa2usc):** weekdays 04:40-13:00 and 14:00-15:10 UTC (`window.busy_utc` in
  `catalog/load-reads.yaml`, user decision 2026-12-02 "fuera de las ventanas de las pipelines diarias"). A live load or
  route-check that could land on qa2usc is refused inside them; run `rtpe-qa quiet-check` before every live qa2usc run
  (sessions and recipes too) and wait when it says busy. The EC tenants hold no dataset1: use their own run-tagged data
  (`rtpe-qa sweep --fixture ec_own`, `rtpe-qa load --dataset ec-own`, tool sessions) and read-only reads of their lists.
- **API contract:** `API-Documentation/` and `specs/` are the guide; `catalog/verified-behavior.yaml` wins when they
  disagree. Record every new difference there (date, realm, tenant, evidence).
- **History:** `docs/work-log-2026-11-28.md` (how these tools came to be: the user's request, decisions, live runs,
  findings, coverage, leftovers) and `docs/design.md` "Pendientes" (open items). Check them before re-testing a known
  finding.
- **Existing flows** (read-only: learn dependencies, payloads and order from them; never edit, install or write there):
  `C:\Projects\Projects\tools\k6`, `...\tools\playwright\RTPE-API-Test-Suite`, `...\tools\testing\RTPEPerformanceTestSuite`
  (production pipelines), `C:\RAFA\SCRIPTS\K6` (local only; never open or print `auth.json`, `token*.txt`,
  `tokenData.json` or any file holding tokens or keys; its static inventory with the tools that send the same
  operations is `catalog/local-k6.yaml`, `rtpe-qa inventory --local-k6`) and
  `C:\Projects\Projects\pronto-azure-devops\azure-devops\pipelines\load-testing\qa2usc` (which account each scheduled
  test uses, so when a tenant is busy).

## 3. Tenants and when to ask
Default in qa1 and qa2: **control-developers** (Control Developers / Rafael Gallardo). Before any live call show realm,
tenant, environment and service account (`session_open` returns them). Ids and policies:
[references/tenants.md](references/tenants.md) (generated).

| Key | Realms | Without asking | Ask first |
|---|---|---|---|
| `control-developers` (default) | qa1, qa2 | smoke and small tests, including create -> evaluate -> delete of little data | load > 5 min, high load, anything that could saturate |
| `rtpe-ec`, `rtpe-ec2`, `rtpe-ec3` | qa2 only | any test: heavy, destructive, indexing, cross-env confirmation, tenant-wide with snapshot/restore | long load (rule 7) |
| `global-platform-qe` | qa1, qa2 | nothing | always (smoke only, or load/perf on its existing data; daily staging load runs use it) |
| `company-p` | qa1, qa2 | nothing | always (its own data for load or smoke; daily runs use it) |
| `smoke-test` (RTPE Smoke Tests) | qa1, qa2 | nothing | always (read-only or create -> delete smoke; keeps no data) |

- "Ask first" accounts open a session only with an approval id of `catalog/approvals.yaml` that covers the account and
  realm, and run only the tools it lists. Every other live command takes `--approval <id>` too and runs only if its
  `commands` cover it (`sweep`, `recipe:<name>`, `security:operations`, `load:<service>`...); the gate
  (`rtpe_qa.auth.authorize`) refuses before any token request or external runner, a dry run prints `approval : NEEDED`,
  and no default ever picks these accounts. Record an approval only after the user gave it (who, when, what).
- One EC account per concurrent live session (lock). Heavy, destructive or disruptive work goes to the EC pool.
- **Cross-tenant confirmation:** when an endpoint fails in one tenant, reproduce it in another allowed tenant (RTPE-EC
  in qa2) before calling it a product bug. qa1 and qa2 share one data set (verified 2026-11-28): a write in qa1 is a
  write to qa2's data, and the twin realm never confirms a product failure (from the agent's network both realms also
  ran Control Developers' requests on the qa1s1 cluster: route-check 2026-12-01; RTPE-EC's went to qa2usc). In qa1 writes stay smoke-size (create -> delete of little data, at
  most 100 items per tool call); short load is allowed (user decision 2026-12-01). Classify
  every failure: product bug, account gap
  (permission), data-dependent, our request, propagation timing, or environment (network, realm).
- Account gaps go to the catalog (`account_gap` in `catalog/lifecycles.yaml`, `denied_services` in
  `catalog/service-accounts.yaml`), not to the findings.

## 4. Non-negotiable rules
1. **Plan, then run.** Every tool has a dry run (exact requests, nothing sent): a dry session, or `live=false`. Small
   tests on control-developers go live without asking but you still show the plan; everything else follows section 3.
2. **Run tag.** Every object you create carries the session's run tag `QA<yyyymmddHHMM><4 chars>`. Cataloged datasets
   (`catalog/datasets.yaml`: DIM1..5, LOOKUP1..15, PM1..10, CURR*, CompanyP objects...) are read-only: read and evaluate
   against them, never write, rename or delete anything in them (the guards refuse it).
3. **Delete only what this session created**, as its ledger proves (2xx create, same account and tenant), in this or a
   later tool call of the same session. Never take a delete target from a list or a search. No bulk deletes.
   Tenant-wide operations (product-dimension configuration, cache invalidation) only on the RTPE-EC tenants in qa2,
   always with a snapshot first and the restore at the end.
4. **Always clean up:** `session_close` deletes in reverse creation order, verifies each object is gone and runs the
   read-only leftover check (must be 0). Every delete is sent once; a failed one is reported and follows the
   approved-cleanup flow (`rtpe-qa approved-cleanup`), never a blind retry. A create that got no answer (timeout) is
   not in the ledger: if the object appears anyway, only the user's explicit approval of that object lets you delete it.
5. **Credentials** never in chat, repo, logs or reports. Never ask the user for keys or tokens; the key PATH comes from
   `PRIVATE_KEY_PATH` or the git-ignored `rtpe-qa.local.yaml`.
6. **Write only inside the repo folder.** Every external folder is read-only.
7. **No long tests** unless the user asks for one explicitly in the current conversation (control-developers: 5 min).
8. **Nothing is posted** to Jira, Teams or ADO on the user's behalf without an explicit request. Drafts are fine.
9. Creating currencies is restricted (user decision 2026-11-27): a standing rule lifts it only for rtpe-ec and rtpe-ec2
   in qa2, where currency deletes work (user decision 2026-11-30); never control-developers, whatever an approval says;
   company-p and smoke-test only with a new approval from the user (`currency-delete-500-repro` is closed). Currency
   codes cannot be deleted: `upsert_currency_code` runs only with rtpe-ec in qa2
   (user decision 2026-11-30), one permanent code `<tag>_K` per session, reported as an accepted permanent leftover.

## 5. Tools (the small pieces)
Every tool does one business action with typed parameters and safe defaults; declares `requires`, `produces` and its
cleanup tool (registered in the ledger on a 2xx); waits until its write is visible (section 7); returns JSON with ids
and names created, status, checks, metrics and evidence (request ids, error ids). Side-effect classes: `read`,
`write-own`, `tenant-wide` (EC only), `forbidden` (never sent).
The full, generated list with parameters: [references/tools.md](references/tools.md).
Dimension tools reach every route variant of the spec: `by=name|id` for every object, or `address` per object
(`{"dimension": "id", "level": "name", "node": "id", "attribute": "name"}`); node tools without `level` use the
dimension-level routes. Ids come from the session's ledger, or are read once by exact name.
Sessions: `session_open` -> tools -> `session_close` (`session_status` at any time).

## 6. Dependencies
What must exist first: [references/dependencies.md](references/dependencies.md). `plan_prerequisites(goal)` returns the
ordered chain with suggested parameters (write mode: a run-tagged mini fixture; read mode: the account's dataset).
- Multi-level nodes: create the parents (upper level) before the children (`add_nodes ... parent_level, parents`).
- A lookup table needs a dimension and a level per access-sequence entry; records need the nodes of their keys and the
  currency and unit of their values (without an approved currency: the dataset currency CURR1/USD as a value only).
- A pricing method needs every table its formulas read; an evaluation needs the method and keys that exist, and records
  when you assert values.
- Product UoM (EC accounts): dimension whose node names are the product ids -> `configure_product_dimension` (snapshot
  first; refused when the tenant already has one: its value cannot be read back) -> `create_uom_category` ->
  `create_uom_units` -> `create_product_uoms` -> `resolve_product_uoms`; `session_close` restores the setting before it
  deletes the dimension. uom sees a new product dimension after 4-34 s. Unit batch delete answers 500 (finding):
  deleting the category removes its units.
- Cleanup runs in reverse: method -> records -> table -> hierarchy -> nodes -> dimension; conversions -> currencies.

## 7. Propagation and caches
- After a write each tool reads until consistent with backoff 1, 2, 4, 8... s (60 s by default, `timeout_s`) and records
  `time_to_consistency_ms` per consumer service. Passing the limit is a `propagation timeout` check (a finding when it
  reproduces).
- Read-after-write on Dimension: `pros-dimension-consistency: HIGHEST`; Conversion: `pros-conv-consistency: HIGHEST`.
- Tenant-wide cache invalidation only on the RTPE-EC tenants (qa2): `invalidate_cache` (conversion, dimension; uom has
  no cache route); elsewhere use retries and consistency headers.
- Searches read the index: `index_dimension` (EC) and then `search_nodes` / `bff_search_nodes` with `wait_s`.
- After a delete, verify gone at HIGHEST. Versioned dimensions converge slowly (verified-behavior
  `dimension-hierarchy-outlives-dimension`).

## 8. Building any test or scenario
1. **Intent** -> test type (`catalog/test-types.yaml`) and services.
2. **Plan**: tools in dependency order (`plan_prerequisites`), data sizes, tenant and account (section 3), metrics and
   pass criteria, cleanup. Prefer an existing executor when it already covers the goal (`rtpe-qa test`).
3. **Dry run** -> show the plan -> ask when sections 3 or 4 require it.
4. **Run**: `session_open --live` -> tools with `live=true` -> checks -> `session_close live=true`.
5. **Report and record** (section 10).

Patterns: **e2e** (the full chain with value assertions: `evaluate_price_items expected=[...]`); **negative** (missing
prerequisite, wrong types, unknown ids, boundary sizes, invalid dates); **contract** (2xx bodies vs the spec);
**security** (no/invalid/foreign tokens, cross-tenant isolation with two tenants, injection in names, paths and queries,
error leakage; `rtpe-qa security`); **concurrency/race** (update records or rename nodes while evaluating);
**propagation** (time from a write to its visibility per consumer); **data scale** (n nodes, n records, batch size);
**short load/performance** (k6 within the budget of the cluster that serves the entrance, `catalog/capacity.yaml` and
`catalog/serving.yaml`: `rtpe-qa load-plan` then `rtpe-qa load`); **routing** (which cluster serves an entrance:
`rtpe-qa route-check`); **UI** (the
Lookup page in Edge: the user signs in once with `rtpe-qa ui login --realm qa2`, then `rtpe-qa ui run --realm qa2
--live`; the saved sign-in in `.tmp/ui-auth` is a credential: never print, copy or attach it).

## 9. Metrics (always)
- Per call: operation, status, latency (ms), retries, bytes, request id or error id.
- Per tool: result, duration, `time_to_consistency_ms`.
- Per session: tools passed/failed, error rate, p50/p90/p95/p99/max per operation, throughput, cleanup result,
  leftovers (must be 0): `runs/<tag>/report.json`, `report.md`, `metrics.csv`, `ledger.jsonl`.
- Load: k6 `http_req_duration` percentiles, rps, failure rate, checks; compare with the Prometheus baseline
  (`rtpe-qa compare`) and the capacity budget.
In chat: a short table or chart.

## 10. Findings and reporting
- Reproduce, minimize the payload, change one factor at a time, confirm in a second tenant (the twin realm shares the
  data, so it is no confirmation), then record it in
  `catalog/verified-behavior.yaml` (date, realm, tenant, evidence, request and error ids, hypothesis, status).
- After live runs: `rtpe-qa leftovers --run-tag <tag> --live` (must be 0), `rtpe-qa verified --record`,
  `rtpe-qa matrix --write`.
- Report: what ran, where (realm, tenant, environment, account, and the cluster that served it), results, metrics,
  evidence, cleanup, next step.

## 11. In chat
Reply in the user's language, briefly. Show the plan table before live runs. Ask one decision at a time, with a
recommendation.
