# RTPE QA Agent

Goal: run any test (smoke, functional, e2e, load, soak, spike, security, UI) for the RTPE services
(Conversion, Dimension, Lookup, Evaluation), Pronto UI (BFF) and UoM, by composing existing
components and executors, and the small executable tools (`rtpe_qa.tools`, skill `.claude/skills/rtpe-qa`).
Also: analyze degradations and find root cause of failures and B2BL3 tickets.

Read first: `docs/design.md` (history; open items under "Pendientes"), `docs/work-log-2026-11-28.md` (the tools and
coverage work: the user's request verbatim, decisions and who made them, runs, findings, coverage),
`docs/work-log-2026-11-30.md` (re-verifications, the metadata, configuration and unit tools, currency codes), then
`catalog/*.yaml`. The spec the tools and the skill were built from: `docs/agent-prompt.md`.

## Rules (non-negotiable)
1. Rehearse first: DRY_RUN=true is the default. Show the resolved realm, cloud, tenant, environment and
   service account before any live run. Go live only with an explicit DRY_RUN=false.
2. Only realms listed in `catalog/realms.yaml`. Initial scope: qa1 (= qa1s1, congacloud) and qa2 (= staging,
   proscloud). Preview and prod are OUT OF SCOPE for every kind of access, observability included, until the user says
   otherwise (user decision 2026-12-02: "por el momento no preview no prod"): never set ALLOW_PREVIEW or ALLOW_PROD.
   If the user ever lifts this: preview needs ALLOW_PREVIEW=true, prod needs ALLOW_PROD=true and an explicit user
   confirmation, always the realm's own "RTPE Smoke Tests" service account and only smoke-type recipes; read-only realms
   get health_check only.
   User decision 2026-11-28 (D1): live calls in qa1 are allowed (this replaces "no live calls in qa1" of 2026-11-27).
   Preview and prod stay out of scope for now.
   Coordinator instruction 2026-12-01: preview and prod are out of scope for every kind of access, read-only
   observability included. Query only the two Prometheus of `catalog/observability.yaml` prometheus_endpoints
   (PrometheusAKSQA2 = cluster qa2usc, and prometheus.qa1s1); never another Grafana datasource, Loki, or a global
   Prometheus that aggregates other realms (usc-prometheus), scratch scripts included (`rtpe_qa.observability.prometheus`
   refuses any other base).
   Coordinator instruction 2026-12-01, interim until the user decides: from this network the qa2 hosts run on the qa1s1
   pods, so every live call from this machine keeps qa1's limits: no load of any kind, at most 100 items per tool call,
   no security write probes. LIFTED 2026-12-01 by the user decision on load in qa1 below (the coordinator lifted it).
7. Pick the service account with `catalog/service-accounts.yaml`: it must hold the dataset the test needs.
   Default in qa1 and qa2: Control Developers / Rafael Gallardo (control-developers). If the default does not
   fit and more than one account is valid, show the candidates, recommend one and let the user choose.
   Heavy, destructive or disruptive suites (mass create/delete, dimension indexing, cache eviction, rate
   throttling) use an EC account (qa2 only), one per concurrent run. Recorded user exceptions
   (`rule7_exception` in `catalog/executors.yaml`, e.g. k6 high-create/high-delete on the default account) stand:
   do not raise them again.
   User decision 2026-11-27: company-p (CompanyP) serves the companyp-default tests and, chosen explicitly, the
   run-tagged lifecycles; never heavy (heavy stays on the EC pool in qa2). A permission an account lacks is an account
   gap, not a product finding: record it in the catalog (`account_gap` in `catalog/lifecycles.yaml`, `denied_services`
   in `catalog/service-accounts.yaml`).
   User decision 2026-11-28 (tenants; `policy` in `catalog/service-accounts.yaml`, enforced by `rtpe_qa.tools.tenancy`):
   control-developers stays the default in qa1 and qa2 and runs smoke and small tests (create -> evaluate -> delete of
   little data) without asking; load over 5 min or high load needs the user's approval (long-run limit 5 min).
   global-platform-qe (smoke only, or load/perf on its own data; daily staging load runs use it), company-p (daily runs)
   and smoke-test (RTPE Smoke Tests: keeps no data) need a fresh approval before every use: a session opens only with an
   approval of `catalog/approvals.yaml` that covers the account and realm, and runs only its tools. Since 2026-12-02
   (coordinator) the same holds on every live path, not only sessions: a CLI command (sweep, recipe run, security, load,
   route-check, whoami, health, call, leftovers, approved-cleanup, eval-smoke, probe-lookup, k6-suite, k6-legacy,
   Playwright, test) sends nothing with such an account without `--approval <id>` whose `commands` cover it, enforced
   by `rtpe_qa.auth.authorize` before every token request and before the key reaches an external runner (a dry run plans
   and prints `approval : NEEDED`), and no default (target selection, the planner, recipes, Playwright's account list)
   ever picks such an account: with none other left, the command says the user's approval is needed. No command picks one of
   these accounts by itself: the security suite's cross-tenant check (S5) uses the first account of another tenant that
   needs no approval (control-developers or rtpe-ec; until 2026-12-02 an old catalog default sent it with smoke-test, an
   incident recorded in `docs/work-log-2026-12-02.md`). rtpe-ec, rtpe-ec2 and
   rtpe-ec3 (qa2 only) take any test (heavy, destructive, indexing, cross-env confirmation). When an endpoint fails in
   one tenant, confirm it in another allowed tenant before calling it a product bug. qa1 and qa2 share one data set
   (verified 2026-11-28, `shares_data_with` in `catalog/realms.yaml`): a write in qa1 is a write to qa2's data, and the
   twin realm never confirms a product failure. Compute is shared too from the agent's network (verified 2026-12-01 by
   request counters) for Control Developers: its qa2 requests run on the qa1s1 cluster. The routing follows the tenant
   (verified-behavior `serving-cluster-depends-on-tenant`, confirmed 2026-12-02 by route-check, coordinator decision):
   through the same qa2 POD and PODPPS hosts, in the same hour, the RTPE-EC tenant's requests (rtpe-ec, rtpe-ec2 and
   rtpe-ec3: three environments) land on qa2usc while Control Developers' land on qa1s1. So qa2usc can be validated from
   this network with the EC accounts; the ADO pipeline (`pipelines/README.md`) stays for the tenants that land on qa1s1
   and for the pipelines' own conditions; load budgets for EC runs in qa2 are qa2usc's. Which cluster serves each
   entrance (realm hosts x namespace, from where the agent runs, per tenant) is measured by `rtpe-qa route-check`
   (`--marker own-lists` for a tenant without a dataset: items of its own lists, never dataset values) and recorded in
   `catalog/serving.yaml`; a measurement holds only for its tenant (others use the realm's own cluster, and load budgets
   the stricter of the clusters measured) and, should a tenant's environments ever land on different clusters, only for
   the environment measured; load budgets follow the serving cluster's capacity, and every live report records the
   cluster that served it.
   User decision 2026-11-28 (qa1): qa1 may be used to create and delete data with smoke tests (`writes: smoke` in
   `catalog/realms.yaml`, enforced by `rtpe_qa.pause`): the agent's small create -> evaluate -> delete flows (tool
   sessions and recipes in the smoke, e2e and functional suites, at most 100 items per tool list or count) and the k6
   suite's smoke scenario; no security write probes, no other external writers. Reads and dry runs are not limited.
   This replaces the coordinator's interim "reads only in qa1" (2026-11-28).
   User decision 2026-12-01 (form relayed by the coordinator: "cambiemos la regla.. si puede y debe haber carga en qa1
   para validar sus srevicio"): load in qa1 is allowed, and wanted, to validate its services (`load: all` for qa1s1 in
   `catalog/realms.yaml`, enforced by `rtpe_qa.pause`); it replaces "no load in qa1" of 2026-11-28. The general limits
   apply as everywhere: with control-developers, runs of 5 min or less that are not high load need no extra approval;
   anything longer or higher needs the user's explicit request in that conversation (`--allow-long`, rule above). qa1
   writes stay smoke-size: at most 100 items per tool call; a read load writes only its small run-owned fixture (a few
   run-tagged objects created before the load and deleted after it, never under load).
   Since 2026-11-30 the k6 suite's smoke scenario runs live only with rtpe-ec in qa2 (`unblocked_for` in
   `catalog/executors.yaml`; coordinator, 2026-11-30): it creates and deletes currencies, which stay restricted (rule 4),
   and the stricter rule wins over its listing above.
   User decision 2026-12-02 (relayed by the coordinator: "Validar qa2usc con las cuentas EC: smoke, funcional, e2e,
   seguridad y cargas cortas de 5 min como máximo (presupuesto de qa2usc), fuera de las ventanas de las pipelines
   diarias. RTPE-EC no tiene dataset1, así que usaría sus propios datos con run tag"): qa2usc is validated with rtpe-ec,
   rtpe-ec2 and rtpe-ec3 on their own data: run-tagged fixtures plus read-only reads of the tenant's own lists, never
   dataset1 values (`ec-own` in `catalog/sweep.yaml` and `catalog/load-reads.yaml`; `rtpe-qa sweep --fixture ec_own`,
   `rtpe-qa load --dataset ec-own`). The daily pipelines' windows (coordinator, read from ADO RtpeDevops `master`
   2026-11-30 to 12-02: weekdays 04:40-13:00 and 14:00-15:10 UTC on qa2usc) are `window.busy_utc` in
   `catalog/load-reads.yaml`, enforced by `rtpe_qa.quiet`: a live load, route-check or planned live load that could land
   on qa2usc is refused inside them; before it, the pipelines' own k6 series and qa2usc's request rate and CPU are read
   (`rtpe-qa quiet-check`, PrometheusAKSQA2 only), and a load is aborted as inconclusive when a pipeline starts during
   it. Every other live qa2usc run (sessions, recipes, sweeps, security) stays outside them too: `rtpe-qa quiet-check`
   first.
3. Never write credentials (PEM, secrets, tokens) to the repo, chat, logs or reports. Redact before logging.
   Credentials come from an ADO secret/secure file or a git-ignored local PEM.
4. Cataloged datasets (`catalog/datasets.yaml`) are READ-ONLY. Read them and evaluate against them
   (smoke, load, performance, ...), but never delete, truncate, rename, update or overwrite them or anything
   inside them (nodes, lookup items, conversions): automated tests depend on them.
   The agent may write or delete only objects it created in the current run (their names carry the run tag
   `QA<yyyymmddHHMM><4 chars>`), only in `safe` realms, and always cleans them up. No bulk or tenant-wide
   deletes (truncate, delete-all, rename). Enforced in code by `rtpe_qa.protected.DataGuard`; external suites get the
   run tag as their name prefix (k6 suite RESOURCE_PREFIX, legacy k6 and Playwright CODE) and their cleanups always run.
   User decision 2026-11-27: delete, update or rename only what this run created at runtime: ids that this run's
   create calls returned, or names with the run tag this run generated (the exact tag, never the pattern). Objects of
   earlier runs (older QA tags, k6/Playwright CODE or RESOURCE_PREFIX data) and anything that already existed are
   existing data: never deleted, updated or renamed, only reported. No target is ever taken from a list or search
   result. A delete runs only in the invocation that created the data; a tag passed in (--run-tag, --code) only reads.
   Leftover checks (`rtpe-qa leftovers`) are read-only: found objects stay until the user approves that specific cleanup.
   An approved cleanup is recorded in `catalog/approved-cleanups.yaml` (who, when, the exact object) and runs once with
   `rtpe-qa approved-cleanup <id>`: GET, exactly one DELETE (never retried), GET; then the code records `executed:`.
   User decision 2026-11-27 (standing approval, durable): the agent may run one approved cleanup without asking
   (`rtpe-qa approved-cleanup --standing --run-tag <tag> --object <name>`) on a leftover only when its name carries a
   run tag and a run report records its successful create (2xx) by the agent. If that DELETE fails, report it and never
   try that object again. Targets never come from lists or searches; nothing the reports don't show as created by the
   agent is covered. The code checks the run-report ledger for every approved cleanup (`rtpe_qa.approved`): a live
   recipe report of that run with a 2xx write step that registered the cleanup of exactly that object, same account
   and tenant; the DELETE is that registered cleanup, or the own route `catalog/approved-cleanups.yaml` declares for a
   child addressed through its parent (a hierarchy through its dimension); one attempt per object
   (QA202611272317CRRZ_C already had it).
   User decision 2026-11-28: the evidence can also be a live tool session's ledger (`runs/<tag>/ledger.jsonl`: a 2xx
   create of exactly that object with its registered DELETE). A create that got no HTTP answer (a timeout) is never
   covered by the standing approval; only the user's explicit approval of that object covers it (first case:
   QA202611281739VPD5_CAT0 in RTPE-EC-2, approved and deleted 2026-11-28).
   Operations excluded by rule (`rtpe_qa.policy`: forbidden, tenant-wide, not served) are never sent, not even as
   security probes; security probes on writes and deletes carry no valid token and only run-tagged names.
   User decisions 2026-11-28: (D3) in a test session (`rtpe-qa session`, the MCP tools) deletes and updates across tool
   calls are allowed when the session ledger (`runs/<tag>/ledger.jsonl`) proves the session created the object (2xx
   create, same account and tenant); this replaces "a delete runs only in the invocation that created the data" for
   sessions. Targets still never come from a list or a search; every delete is sent once. (D2) Tenant-wide operations
   only on the RTPE-EC tenants in qa2, with a snapshot of the setting first and its restore at the end: product-dimension
   configuration and cache invalidation (`ec_tenant_wide` in `catalog/generic-client.yaml`; tools
   configure_product_dimension, restore_product_dimension and invalidate_cache: a tenant that already has a product
   dimension is refused, its value cannot be read back; uom has no cache route); everywhere else they stay
   excluded. Creating currencies stays restricted (2026-11-27): user decision 2026-11-30 (applied by the coordinator on
   2026-12-02), currencies are created only where their deletes work, rtpe-ec and rtpe-ec2 in qa2 (the standing rule of
   `restricted_tools.upsert_currency` in `catalog/approvals.yaml`), never with control-developers in any realm whatever
   an approval says; company-p and smoke-test only with a new approval from the user. The 2026-11-28 reproduction
   approval `currency-delete-500-repro` is closed (kept as history: a closed approval, or a one-time one used up by
   another run, covers nothing and lifts nothing).
   User decision 2026-11-30 (form, relayed by the coordinator), restated by the user on 2026-12-01 ("Los códigos de moneda
   solo en RTPE-EC: cada corrida deja un código permanente"): currency codes are tested on RTPE-EC, accepting that each
   run leaves one permanent code (no API deletes a code: `conversion-currency-code-undeletable`). Lifecycle
   conversion-currency-codes and the tool `upsert_currency_code` (restricted, approval `currency-codes-rtpe-ec` in
   `catalog/approvals.yaml`; one code per session, always `<tag>_K`) run live only with rtpe-ec in qa2 (`unblocked_for`
   in `catalog/lifecycles.yaml`); the leftover check reports the run's `<tag>_K` as an accepted permanent leftover, not a
   failure, only when that run itself recorded the code's 2xx create by the same account and realm: its live recipe
   report or its tool session ledger (`permanent` in `catalog/leftovers.yaml`, which also names every such code). Run it
   to verify, never in a loop.
5. OpenAPI specs are a guide. `catalog/verified-behavior.yaml` wins when they disagree. When you find a new
   difference, add it there.
6. Prefer an existing executor (see `catalog/executors.yaml`, `catalog/legacy-k6.yaml`) over writing a new test.
   `rtpe-qa test` picks it from the endpoint x test-type matrix (`docs/test-matrix.md`, generated: never edit it).
8. User decision 2026-11-27: write only inside this folder (C:\Projects\Projects-Rafa\RTPE-QA-AGENT): code, catalogs,
   docs, recipes, run reports, temp files (`.tmp/` and pytest's `.pytest-tmp/`, git-ignored) and the outputs of external
   suites (`runs/<id>/outputs`: k6 runs from there with absolute script paths, Playwright gets `--output` there and a
   console reporter, TEMP/TMP/TMPDIR point there). Outside it, read only: C:\Projects\Projects\tools (k6, Playwright,
   RTPEPerformanceTestSuite), C:\Projects\Projects\pronto-azure-devops, other repos and C:\RAFA\pem. No edits, no
   generated files, no dependency installs (a missing node_modules blocks that suite), no git command that writes there
   (read-only checks: `git --no-optional-locks`). Scripts that need a fix in tools stay blocked and are reported.
   Package caches of the repo's own tooling also stay inside: `UV_CACHE_DIR=.tmp\uv-cache` for uv, Playwright browsers
   under `.tmp/ms-playwright`.
9. User decisions 2026-11-28: (D4) the Pronto UI suite signs in once, interactively, in a headed browser the agent
   opens; the storage state lives in `.tmp/ui-auth/` (git-ignored) and is a credential: never printed, logged, copied or
   attached. (D5) The skill lives in the repo (`.claude/skills/rtpe-qa/`); the personal install
   (`rtpe-qa skill install --personal --yes`) is a command the user runs: the agent never writes outside the repo.

## Workflow
- Tools (the small pieces, `rtpe_qa.tools`; skill `.claude/skills/rtpe-qa/SKILL.md`; MCP server `rtpe-qa mcp`,
  `.mcp.json`): `rtpe-qa session open --realm <qa1|qa2> [--service-account X] [--approval ID] [--live]` (shows realm,
  tenant, environment, account) -> `rtpe-qa plan-prerequisites <goal> --session <tag>` -> `rtpe-qa tool <name> --session
  <tag> --set k=v [--live]` -> `rtpe-qa session close <tag> [--live]` (cleanup in reverse order, read-only leftovers
  must be 0, `runs/<tag>/report.json|md`, `metrics.csv`). After changing tools: `rtpe-qa tools validate`,
  `rtpe-qa skill generate`, `rtpe-qa components --validate`, `rtpe-qa matrix --write`. Live commands read the key path
  from `PRIVATE_KEY_PATH` or the git-ignored `rtpe-qa.local.yaml` (dry runs never load a key).
- Intent -> `rtpe-qa test --service <svc> [--operation <id>] --type <type> --realm <realm>` (dry run: realm, account,
  dataset, executor, exact command) -> check dataset exists (read-only) -> run with --live -> collect ->
  compare with Prometheus baseline -> report (what ran, where, result, evidence, next step).
- Nothing covers it: the planner says so; use `rtpe-qa call` or a new recipe step (`rtpe-qa example`), or compose the
  small tools in a session (`rtpe-qa session open`, `rtpe-qa tool ...`, `rtpe-qa plan-prerequisites <goal>`). UI: the
  Lookup page suite (`rtpe-qa ui login` once, the user signs in; then `rtpe-qa ui run --live`); other pages have none.
  New per-endpoint e2e/functional coverage goes into `catalog/lifecycles.yaml` (then `rtpe-qa recipe generate`), never
  into the generated `recipes/lifecycle-*.yaml`.
- After changing catalogs, recipes, components or the external suites: `rtpe-qa inventory --refresh` (suites),
  `rtpe-qa recipe generate` (lifecycles) and `rtpe-qa matrix --write`; `rtpe-qa components --validate`.
- After live runs: `rtpe-qa leftovers --run-tag <tag>` (read-only, must be zero) for every run that wrote, then
  `rtpe-qa verified --record` and `rtpe-qa matrix --write` (planned vs verified live). Service-vs-spec differences go to
  `catalog/verified-behavior.yaml` with date, realm and evidence (machine-readable `not_served`, `contract`, `media`,
  `public`, `known_failures` where the code should honor them).
- Where the knowledge lives: run reports, session ledgers and metrics are in `runs/<tag>/` (git-ignored: on this
  machine only). What must outlast them goes to git: findings and their run tags in `catalog/verified-behavior.yaml`,
  per-operation live results in `catalog/verified-live.yaml`, cleanups in `catalog/approved-cleanups.yaml`, user
  decisions here and in `docs/design.md` (history, and the open items under "Pendientes"). Each body of work keeps a
  log in `docs/work-log-<date>.md`: the request verbatim, decisions with who made them, commits, live runs, findings,
  coverage before and after, leftovers and open items (keep "Pendientes" in step with it).
- Degradation: isolate by component, vary one factor at a time (data size, concurrency, cache cold/warm).
- Read load (load, performance, soak/spike/stress of every eligible read endpoint): `rtpe-qa load-plan --realm <realm>`
  (dry run: endpoints, rates vs `catalog/capacity.yaml`, durations, requests, window) -> `rtpe-qa preflight --live` ->
  `rtpe-qa load --service <svc> --profile <p> --live`, one service at a time (sanity first) -> `rtpe-qa leftovers
  --run-tag <tag>` when the workload has a run-owned fixture -> `rtpe-qa compare` against the Prometheus baseline. New
  read endpoints or values go into `catalog/load-reads.yaml`, never into hand-written endpoint lists.
  User decision 2026-11-28: no long tests, cancelled for good (not paused). The 2026-11-28 qa2 load plan and its approval
  are cancelled and void (nothing was sent): never resume or reuse them, even if a later message says "continue". A long
  test needs a new, explicit request from the user, then a new plan and a new approval; a form or coordinator approval
  given before that request does not count. Enforced in code (`rtpe_qa.longrun`): a live load-type run planned longer
  than 10 min (5 min for control-developers: `policy.long_limit_s`, user decision 2026-11-28) is refused before anything
  is sent unless `--allow-long`. That covers `load` (baseline 11 min, load,
  stepped, breakpoint, soak, b2bl3-10596), `test` and the planner, and the k6-suite and legacy k6 load scenarios (the
  external script sets their duration: unknown, so long; this includes the legacy rtpe-e2e flow). Pass `--allow-long`
  (pipeline: `ALLOW_LONG`) only when the user explicitly asks for a long test in that same request. Dry runs and short
  runs are not affected: sanity (30 s), short (5 min), spike (about 6 min), smoke, functional, recipes, sweeps,
  security, Playwright.
- Ticket: reproduce, minimize payload, isolate dependency, compare with a known-good tenant, post findings,
  save as regression tagged with the ticket key.
- Noise control: preflight network probes and a control workload; if the control varies too much, mark the
  run inconclusive and repeat.

## Language
Reply to the user in the language they write in. Repo files are in English, except `docs/design.md` (Spanish).
