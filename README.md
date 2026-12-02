# RTPE QA Agent

Runs and analyzes tests for the RTPE services (Conversion, Dimension, Lookup, Evaluation), Pronto UI and UoM.
Read `CLAUDE.md` (rules) and `docs/design.md` (design, in Spanish) first. Catalogs live in `catalog/`.

## Setup (Windows, PowerShell)

```powershell
cd C:\Projects\Projects-Rafa\RTPE-QA-AGENT
uv sync
$env:PRIVATE_KEY_PATH = "C:\RAFA\pem\Staging\privatekey.pem"   # never commit or print it
$env:RTPE_QA_HTTP_TIMEOUT = "90"                                # optional, seconds (default 30): slow paths such as a
                                                                # currency delete in Control Developers (15-18 s)
uv run pytest                                                   # unit tests, no network
```

qa1 (qa1s1, congacloud) and qa2 (staging, proscloud) share one data set (verified 2026-11-28): a write in qa1 is a write to
qa2's data (shared compute is not verified). Confirm a product failure in another tenant (RTPE-EC in qa2), not in the
twin realm. In qa1 writes stay smoke-size (create -> delete of little data, at most 100 items per tool call) and load is
allowed, and wanted, to validate its services within the general limits (user decision 2026-12-01, replacing "no load"
of 2026-11-28; `writes: smoke`, `load: all` in `catalog/realms.yaml`).

Which cluster serves the agent's requests is measured, not assumed (`rtpe-qa route-check`, `catalog/serving.yaml`): from
this computer every qa1 and qa2 entrance (POD and PODPPS hosts) serves Control Developers from the qa1s1 cluster
(2026-12-01, again 2026-12-02), while the RTPE-EC tenant's requests (rtpe-ec, rtpe-ec2, rtpe-ec3) through the same qa2
POD and PODPPS hosts land on qa2usc (route-check 2026-12-02, verified-behavior `serving-cluster-depends-on-tenant`,
confirmed): the routing follows the tenant, so a measurement holds only for the tenant it was made with (other tenants use
the realm's own cluster; load budgets the stricter of the clusters measured). qa2usc can therefore be validated from
this computer with the EC accounts (their qa2 load budgets are qa2usc's); the ADO pipeline (`pipelines/README.md`) stays
for the tenants that land on qa1s1 and for the ADO agents' own network. Load budgets use the capacity of the serving
cluster; `compare`, run reports ("Served by"), tool sessions and `catalog/verified-live.yaml` (`served_by` per run: a
run's own server-side comparison first, then a route-check of its tenant and entrance) record it, and the matrix shows
verified results per serving cluster.

## Commands

```powershell
# One entry point: the best EXISTING executor for a service (or one operation) and a test type. Dry run by default.
uv run rtpe-qa test --service lookup --operation getTableMetadataByName --type contract --realm qa2
uv run rtpe-qa test --service evaluation --path "POST /method/{method-reference-type}/{method-reference}/{values}/batch" --type performance --realm qa2
uv run rtpe-qa test --service conversion --type e2e --realm qa2          # whole service: the executors that together cover it
uv run rtpe-qa test --service evaluation --operation getValues --type load --realm qa1 --dataset dataset2
uv run rtpe-qa test --service lookup --operation getTableMetadataByName --type contract --realm qa2 --live   # runs the planned command
# types: smoke functional contract e2e load soak spike stress performance security ui (catalog/test-types.yaml)

uv run rtpe-qa matrix                                  # endpoint x test-type summary and main gaps
uv run rtpe-qa matrix --executors                      # executor ids (for rtpe-qa test --executor)
uv run rtpe-qa matrix --write                          # regenerate docs/test-matrix.md and docs/test-matrix.json
uv run rtpe-qa inventory --check                       # did the external suites change since catalog/suite-routes.yaml?
uv run rtpe-qa inventory --refresh                     # rescan them (static analysis, nothing is executed)
uv run rtpe-qa inventory --local-k6                    # the local scripts of C:\RAFA\SCRIPTS\K6 -> catalog/local-k6.yaml (token files never read)
uv run rtpe-qa components --validate                   # component manifests (components/*.yaml)

# Small tools in a test session (ledger, guards, metrics, cleanup); the same tools over MCP (rtpe-qa mcp, .mcp.json)
uv run rtpe-qa tools list                                                  # 97 tools; rtpe-qa tools describe <name>
uv run rtpe-qa plan-prerequisites create_product_uoms                      # the ordered chain and the cleanup order
uv run rtpe-qa session open --realm qa2 --service-account rtpe-ec --live   # run tag, target, ledger
uv run rtpe-qa tool create_dimension --session <TAG> --set 'name=${tag}_D' --set levels=L1 --live
uv run rtpe-qa tool add_nodes --session <TAG> --set 'dimension=${tag}_D' --set level=L1 --set names=1,2,3 --live
uv run rtpe-qa tool read_dimension --session <TAG> --set 'name=${tag}_D' --set level=L1 --set node=1 --set by=id --live   # every dimension tool: by=name|id, or address per object
uv run rtpe-qa session close <TAG> --live                                  # cleanups (reverse order), leftovers, report
uv run rtpe-qa session replay <OLD_TAG> --session <TAG> --live             # an earlier session's tool calls in another session (other tenant), dataset objects never sent
uv run rtpe-qa skill install --personal                                    # shows what would be copied; you run it with --yes

# Pronto UI (extra: uv sync --extra ui; Microsoft Edge through Python Playwright)
uv run rtpe-qa ui login --realm qa2                    # a headed Edge opens on the Lookup page: you sign in once (.tmp/ui-auth)
uv run rtpe-qa ui run --realm qa2 --live               # headless checks of the Lookup page, report and screenshot under runs/

uv run rtpe-qa realms                                  # enabled realms: qa1 (= qa1s1, congacloud), qa2 (= staging, proscloud)
uv run rtpe-qa route-check --realm qa2 --namespace PODPPS               # DRY RUN: the marker burst (read-only GETs of dataset1, <= 2 min, <= 5 rps per service)
uv run rtpe-qa route-check --realm qa2 --namespace POD --live --record  # which cluster's counters received it -> catalog/serving.yaml
uv run rtpe-qa route-check --realm qa2 --service-account rtpe-ec --service conversion --service dimension --service evaluation --service lookup
                                                                        # a tenant without a dataset: items of its own lists (--marker own-lists)
uv run rtpe-qa route-check --analyze <TESTID> --record                  # analyze an earlier burst (e.g. one an ADO agent sent): Prometheus reads only
uv run rtpe-qa route-check --realm qa2 --service-account rtpe-ec2 --auth malformed --service conversion --service dimension --service evaluation --service lookup
                                                                        # where a security probe kind lands (none|malformed|unsigned|other-service: S1-S4)
uv run rtpe-qa quiet-check --duration 5m                                # before a live qa2usc run: busy windows of the daily pipelines, their k6 series, qa2usc rps and CPU (exit 3 = wait)
uv run rtpe-qa accounts --realm qa2 --suite load --dataset dataset1
uv run rtpe-qa capacity --realm qa2                    # resources, last-month load and load budget
uv run rtpe-qa doctor --realm qa2 --offline            # no network
uv run rtpe-qa doctor --realm qa2                      # also checks login host, Prometheus and Grafana
uv run rtpe-qa health --realm qa2                      # DRY RUN: prints the 22 planned GETs, sends nothing
uv run rtpe-qa health --realm qa2 --live               # really sends them (read-only)
uv run rtpe-qa health --realm qa1 --live
uv run rtpe-qa probe-lookup --realm qa2 --live         # read-only: why GET /table fails (consistency, cache, per table)
uv run rtpe-qa eval-smoke --realm qa2 --live           # PM1..PM5, one batch of 10 each, values checked (changes no data)
uv run rtpe-qa eval-smoke --realm qa2 --live --currency 17 --version v2

# Generic client: any of the 519 operations of specs/ by service + operationId
uv run rtpe-qa ops --service lookup --kind read          # list operations (! forbidden, ~ disruptive)
uv run rtpe-qa call --realm qa2 lookup <operationId> --path table-name=LOOKUP1            # DRY RUN: guards + planned URL
uv run rtpe-qa call --realm qa2 lookup <operationId> --path table-name=LOOKUP1 --live     # read: allowed anywhere
uv run rtpe-qa run-tag                                   # QA<yyyymmddHHMM><4 chars>
uv run rtpe-qa leftovers --realm qa2 --run-tag <TAG> --live   # read-only: objects carrying a run tag (never deletes)
uv run rtpe-qa approved-cleanup <APPROVAL_ID> --realm qa2      # one leftover the user approved: GET, one DELETE, GET (dry run first)
uv run rtpe-qa approved-cleanup --standing --run-tag <TAG> --object <NAME> --realm qa2   # standing approval: the run-report ledger decides
uv run rtpe-qa whoami --realm qa2 --service-account company-p --approval <ID> --live   # tenant and environment the account really has (uom user-details; the user approves first)
uv run rtpe-qa coverage                                  # operations vs what the components exercise
uv run rtpe-qa coverage --uncovered --service evaluation
uv run rtpe-qa coverage --scan C:\Projects\Projects\tools\k6   # also grep k6/Playwright sources for routes (heuristic)

# Scenario toolkit (dry run by default; add --live to send)
uv run rtpe-qa sweep --realm qa2                         # every GET parameterizable from dataset1 + contract checks
uv run rtpe-qa recipe list
uv run rtpe-qa recipe run dataset1-functional --realm qa2 --live   # read-only functional checks (PMn = 7 x n)
uv run rtpe-qa recipe run negative-reads --realm qa2 --live        # 404s, no 5xx
uv run rtpe-qa recipe run e2e-mini --realm qa2 --live              # own run-tagged data in 4 services, always cleaned up
uv run rtpe-qa recipe generate                         # recipes/lifecycle-*.yaml from catalog/lifecycles.yaml (--check: only verify)
uv run rtpe-qa recipe run lifecycle-dimension-nodes --realm qa2   # generated CRUD lifecycle: every addressing variant, run-tagged
uv run rtpe-qa recipe run lifecycle-dimension-index --realm qa2 --service-account rtpe-ec   # tenant-wide behavior: EC account
uv run rtpe-qa sweep --realm qa2 --service-account company-p --approval <ID> --live   # CompanyP: every GET parameterizable from companyp-default (the user approves first)
uv run rtpe-qa sweep --realm qa2 --service-account rtpe-ec --fixture ec_own --live   # RTPE-EC (no dataset1): a run-owned mini dataset, created, swept, deleted
uv run rtpe-qa load --realm qa2 --service lookup --service-account rtpe-ec --dataset ec-own --profile short --duration 150s   # qa2usc: run-owned fixture + the tenant's lists
uv run rtpe-qa recipe run companyp-smoke --realm qa2 --service-account company-p --approval <ID> --live   # CompanyP: one one-item batch per EvaluationService-*Traffic (the user approves first)
uv run rtpe-qa recipe run lifecycle-lookup-tables --realm qa2 --service-account company-p --approval <ID>   # a lifecycle in CompanyP (prices in USD; dry run: shows whether <ID> covers it)
uv run rtpe-qa security --realm qa2 --live               # S1-S11 read-only security checks
uv run rtpe-qa security --realm qa2 --operations --service lookup   # S1-S4 auth probes on every eligible endpoint (run-tagged)
uv run rtpe-qa security --realm qa2 --operations --retry-from <TESTID> --live   # re-probe only what did not pass there
uv run rtpe-qa verified --record                       # record the live run reports per operation (catalog/verified-live.yaml)
uv run rtpe-qa preflight --realm qa2 --live              # noise control (exit 3 = inconclusive); each probe series starts with an unmeasured warm-up request (connection setup is not noise)
uv run rtpe-qa load-plan --realm qa2                     # read load of every service: endpoints, rates vs budget, durations, requests (dry run)
uv run rtpe-qa load --realm qa2 --service dimension --profile baseline   # performance: every read endpoint at ~0.2 rps, p95/p99 per endpoint
uv run rtpe-qa load --realm qa2 --service lookup --profile short        # load (and performance with >= 50 samples): the p95 rate for 5 min
uv run rtpe-qa load --realm qa2 --service lookup --profile baseline --duration 4m --record-baseline   # performance within 5 min
uv run rtpe-qa load --realm qa1 --service dimension --profile baseline --duration 4m --max-endpoints 47   # 47 endpoints x 0.2 rps = 9.4 rps (under half the ceiling), no fixture
uv run rtpe-qa load --realm qa1 --service dimension --profile baseline --duration 4m --match Attribute   # only the 42 attribute reads (their fixture runs), 8.4 rps
uv run rtpe-qa load --realm qa2 --service lookup --service-account rtpe-ec --profile baseline --duration 4m --rate 0.2   # the EC tenant's lists: GET /table
uv run rtpe-qa load --realm qa2 --service dimension --profile stepped    # load: x1.5 per step from the p95 rate to the ceiling, gated per step
uv run rtpe-qa load --realm qa2 --service lookup --profile baseline --live --record-baseline --allow-long   # 11 min: long, only on the user's explicit request
uv run rtpe-qa load --realm qa2 --profile sanity --workload evaluation-dataset1 --live
uv run rtpe-qa load --realm qa2 --profile b2bl3-10596 --live --allow-long   # 29 -> 106 rps evaluation PODPPS, 27 min: long
uv run rtpe-qa load --realm qa2 --profile spike --workload evaluation-dataset1 --rate 60
uv run rtpe-qa load --realm qa2 --profile soak --workload lookup-dataset1 --rate 5 --duration 4h   # dry run (live: long)
uv run rtpe-qa k6-suite high-evaluate --realm qa2        # existing k6 suite with the agent's target
uv run rtpe-qa k6-suite heavy-create heavy-evaluate --realm qa2 --service-account rtpe-ec2 --live --allow-long   # load scenarios: long; heavy-delete always runs after
uv run rtpe-qa k6-legacy --list                          # legacy tools/k6 scripts: status, types, flows
uv run rtpe-qa k6-legacy evaluation/evaluate-price-items.js --realm qa2 --env RATE=20 --env DURATION=5
uv run rtpe-qa k6-legacy rtpe-e2e --realm qa2 --service-account rtpe-ec --live --allow-long   # create -> use -> delete, one new CODE (its read steps are load scripts: long)
uv run rtpe-qa playwright load verify --realm qa2 --service-account rtpe-ec --live   # delete always runs after load
uv run rtpe-qa compare --realm qa2 --baseline 26h..24h --current 2h --urls   # browser mode: prints URLs, no token
uv run rtpe-qa compare --realm qa2 --baseline 26h..24h --current 2h --baseline-json b1.json --baseline-json b2.json --current-json c1.json --current-json c2.json
uv run rtpe-qa compare --realm qa2 --baseline 26h..24h --current 2h   # direct mode (anonymous from the corporate network, else PROM_TOKEN or GRAFANA_TOKEN)
uv run rtpe-qa compare --realm qa2 --run <TESTID>                     # a load run vs the same window a day earlier: server vs client side
uv run rtpe-qa compare --realm qa2 --run <TESTID> --prometheus staging   # read PrometheusAKSQA2 (qa2usc: the ADO pipelines' cluster) instead
uv run rtpe-qa example lookup createTableMetadata        # body skeleton from the spec
uv run rtpe-qa coverage --scan C:\Projects\Projects\tools\k6 --scan C:\Projects\Projects\tools\playwright\RTPE-API-Test-Suite
```

Reports of live runs: `runs/<testid>/*.json|md` (git-ignored). `rtpe-qa verified --record` keeps the latest live result
per operation and executor in `catalog/verified-live.yaml` (generated, committed); the matrix shows it as **verified live**
next to the planned coverage. ADO: `pipelines/rtpe-qa-agent.yml` (LIVE=false by default; how to register and run it,
including the route check and short loads from the ADO agents' network: `pipelines/README.md`).
On Windows PowerShell 5.1 pass JSON with `--body-file` (it strips double quotes from arguments).

Generic client rules: reads (GET/HEAD and the allowlisted read-only POSTs in `catalog/generic-client.yaml`) work in any
resolved target; `rtpe-qa call` only reads. Writes and deletes run inside recipes, in safe realms, with the run tag the
run generates: only objects whose names carry that tag, or ids that the run's own create calls returned for them (a
rename or an update must keep the tag in the new name). A tag passed in (`--run-tag`) only reads. Anything on a
cataloged dataset, bulk/tenant-wide (truncate, delete-all, cache clear) is refused; tenant-wide changes (indexing,
versions, configuration) need an EC account (qa2). Bodies go out with the media type of the spec (JSON, vendor JSON,
text/plain, form) unless `catalog/verified-behavior.yaml` `media` says the service accepts another one. Specs live in
`specs/`.

Per-operation security probes never carry a valid token. Names in them carry the run tag; UUID parameters get the run's
probe UUID (version 5, derived from the run tag: never an id the services issue) and structured route segments are
well formed (`catalog/security.yaml` operation_probes), because the services match the route before they check the token.
Routes `catalog/verified-behavior.yaml` documents as public (`public`: evaluation GET /ping) pass with a 2xx.

The sweep passes 2xx bodies whose only differences from the spec are documented (`contract` rules in
`catalog/verified-behavior.yaml`) and 404s the dataset tenant gives by data (`expect` in `catalog/sweep.yaml`, with
the error id); every other difference still fails as contract or drift.

User decision 2026-11-27: the agent deletes, updates or renames only what it created in the same run. Objects of
earlier runs (older run tags, k6/Playwright CODE or RESOURCE_PREFIX data) are existing data: `rtpe-qa leftovers` reports
them (read-only) and they stay until the user approves that specific cleanup. A cleanup that fails in its own run
(e.g. a 5xx) is reported the same way; it is never retried by a later run on its own. A cleanup that gets no HTTP
answer at all (transport error) is sent once more on a new connection, in the same run. An approved cleanup is
recorded in `catalog/approved-cleanups.yaml` (who, when, the exact object) and runs once with `rtpe-qa
approved-cleanup <id>`: GET, exactly one DELETE (never retried), GET. Standing approval (user decision 2026-11-27): the
agent runs one such cleanup without asking (`--standing --run-tag <tag> --object <name>`) only for a run-tagged leftover
whose create (2xx) and registered cleanup a live run report of the same account and tenant records (`rtpe_qa.approved`
checks that ledger; a child is deleted through the own route `catalog/approved-cleanups.yaml` declares). A recipe
registers a cleanup as soon as a write answers 2xx, also when the step's other expectations fail.

Permanent leftovers (`permanent` in `catalog/leftovers.yaml`): objects no API can delete, or whose one cleanup was used,
are listed there. User decision 2026-11-30 (restated 2026-12-01): `lifecycle-conversion-currency-codes` and the tool
`upsert_currency_code` (approval `currency-codes-rtpe-ec`, one code per session) run only with rtpe-ec in qa2 and each
run leaves one currency code; `rtpe-qa leftovers` reports that `<tag>_K` as an accepted permanent leftover (not a
failure) only when that run itself recorded the code's 2xx create by the same account and realm (its live recipe report
or its tool session ledger).

Accounts (`catalog/service-accounts.yaml`, listed in the matrix): control-developers (Control Developers / Rafael
Gallardo) is the default in qa1 and qa2. company-p (CompanyP, RTPE-Performance-Testing; user decision 2026-11-27) runs
the companyp-default tests (sweep values in `catalog/sweep.yaml`, `recipes/companyp-smoke.yaml`) and, chosen with
`--service-account company-p`, the run-tagged lifecycles, never the heavy ones. Ids that differ by realm live in
`by_realm` (CompanyP's qa2 environment was read with `rtpe-qa whoami`; qa1 is a TODO: no live calls there yet).

The user's approval before every use (user decision 2026-11-28): company-p, global-platform-qe and smoke-test (policy
`ask_before: always`) are used live only with `--approval <ID>`, an approval of `catalog/approvals.yaml` the user gave
first (who, when, what) that covers the account, the realm and the command (`commands`, e.g. `sweep`,
`recipe:companyp-smoke`, `security:operations`, `load:lookup`) or, in a session (`rtpe-qa session open --approval`),
the tool (`tools`); a one-time approval (`once: true`) is used up by the first live run. The gate
(`rtpe_qa.auth.authorize`) stands before every token request and before the key reaches k6, the legacy scripts or
Playwright, and live commands stop at it right after resolving their target; a dry run plans and prints `approval :
NEEDED ...` or which approval covers it. No default picks those accounts (target selection, the planner, recipes with an
account gap, Playwright in qa1): with no other account left, the command says the user's approval is needed.

An explicitly chosen EC account means the heavy target; disruptive steps still run only in heavy recipes. Recipes with
alternative datasets (`datasets`) read the values of the chosen account's dataset. Account gaps are permissions of an
account, not product findings: a lifecycle's `account_gap` (conversion-units: control-developers and the EC accounts
answer 403 on unit categories, so it runs only with company-p, with the user's approval) and an account's
`denied_services` per realm (company-p has no grant for the rtpe application in qa2: no token is requested, health,
sweep and leftovers skip prontoui, recipes that call it are refused for that account).

Recipes blocked by a finding (`blocked:` in the recipe or the lifecycle model) are counted in the matrix as blocked,
never offered by the planner and never sent live. Since 2026-11-27 (finding conversion-delete-currency-500, user
decision: create no more currencies) e2e-mini and lifecycle-conversion-currencies are blocked, and the lookup fixture
prices its records in an existing currency of the account's dataset (dataset1's CURR1, CompanyP's USD), read-only.

Excluded by rule (`rtpe_qa.policy`): forbidden bulk/tenant-wide deletes, tenant-wide configuration writes
(`tenant_wide_paths`), writes that cannot be tied to run-tagged objects, and routes the service does not serve
(`not_served` in `catalog/verified-behavior.yaml`). The agent never sends them, not even as security probes; the matrix
lists them apart, never as gaps.

Read load (`catalog/load-reads.yaml`, `rtpe_qa.readload`): load, performance and soak/spike/stress for every eligible
read endpoint (GETs and the allowlisted read-only POSTs), one generated workload per service and dataset,
`reads-<service>-<dataset>` (dataset1 with control-developers by default; companyp-default runs as customer_like with
company-p; `ec-lists`, lookup and prontoui only, runs with the EC accounts in qa2: they hold no cataloged dataset, so it
reads only what takes no value, the tenant's lists, among them lookup GET /table and the BFF's lookup list, which answer
500 for Control Developers). Requests come from the sweep's parameterization of the dataset plus the model's values and bodies;
endpoints whose only answer on the dataset tenants is an error run on that path with the expected status (`negative`);
endpoints only own objects parameterize (attributes, links, user data, unit conversions, UoM categories and units by id)
read a small run-tagged fixture created before the load and deleted after it, never under load. Known failures of the tenant and account gaps are not
sent. Before k6, a verification pass sends every endpoint once; what does not answer as expected is not loaded. Rates
come from `catalog/capacity.yaml`:
- performance (`baseline` profile): about 0.2 rps per endpoint for 10 min; per-endpoint p95/p99 gated at 1.2x the
  baseline recorded with `--record-baseline`, or an absolute ceiling until one exists;
- short load and performance check (`short`): the p95 rate (never above it) for 5 min (30 s ramp, 270 s hold), within
  control-developers' 5-min limit. Load verdicts for every loaded endpoint; performance verdicts only for endpoints with
  at least 50 samples (at 1 rps that is evaluation's 29 rps only; `baseline` --duration 4m gives the others 0.2 rps per
  endpoint in 5 min). Where endpoints x 0.2 rps is too high for the serving cluster (for example over half its ceiling),
  `--max-endpoints N` loads only N dataset endpoints (dataset ones first, by key) at 0.2 rps each, without the run-owned
  fixture, and `--match REGEX` only the endpoints whose operationId matches (the fixture runs only when one of its reads
  matches), so a service can be split into several runs; the others are listed as not sent and get no verdict;
- load (`stepped`): from the p95 rate, x1.5 per step up to the budget ceiling. Each step is its own k6 run and is gated
  before the next one, so the first failed gate stops the ramp;
- soak: the p95 rate for 4 h in 80-minute segments, with a drift gate;
- spike: from the p95 rate to the highest rate a load run passed, with a recovery gate;
- stress (`breakpoint`): capped at the ceiling unless the user allows more.

Each profile declares the matrix columns it verifies (`types` in `catalog/load-profiles.yaml`); a run records a verdict
per endpoint and type (`load:<workload>@<type>` in `catalog/verified-live.yaml`), so a short run verifies the load column
and a baseline run the performance column, never soak/spike/stress. k6 picks endpoints round-robin (even samples) and
sends `Accept-Encoding: gzip, deflate` as browsers and the agent's client do (uncompressed lists such as conversion's
listUom take several times longer).

k6 gets whole requests per minute (it rejects fractional rates) and runs with `--no-usage-report`. Its metrics stay in
`runs/<testid>/`; nothing is written to Prometheus unless `--prom-rw` is passed. Writes under load stay with the k6
suites on an EC account. `rtpe-qa load-plan` prints the whole plan without sending anything: endpoints, rates against
the budget, durations, requests, k6 presence and the window to avoid scheduled qa2 jobs.

Server side: `rtpe-qa compare --realm qa2 --run <testid>` reads the run's k6 window and the same window a day earlier in
the Prometheus of the cluster that served the run (its report's `serving`, else `catalog/serving.yaml`: from this
computer that is qa1s1's for qa1 and qa2, measured by `rtpe-qa route-check` 2026-12-01; PrometheusAKSQA2 only sees the
ADO pipelines). It checks that the server-side increase in
requests matches what k6 sent (or says it is inside the baseline's noise), and reports server-side p95/p99, 5xx, CPU,
throttling and restarts next to the client side (k6 counts 5xx itself: `rtpe_http_5xx`). Result:
`runs/<testid>/compare-server.json|md`. uom and pronto-ui expose no request metrics (CPU only).

No long tests (user decision 2026-11-28, enforced by `rtpe_qa.longrun`): a live load-type run planned longer than
10 min is refused before anything is sent (no token, fixture or process) unless `--allow-long` is given, and the agent
gives it only when the user explicitly asks for a long test in that same request. This covers `load` (baseline 11 min,
load, stepped, breakpoint, soak, b2bl3-10596), `test` (the plan shows each step's duration and marks long steps;
`load-plan` marks them with `*`), and the k6-suite and legacy k6 load scenarios, whose duration the external script
sets: unknown, so long. Sanity (30 s), spike (about 6 min), dry runs and the other commands are not affected. The ADO
pipeline has `ALLOW_LONG` (default false). The 2026-11-28 qa2 load plan and its approval are cancelled and void.

Lifecycle recipes: `catalog/lifecycles.yaml` describes fixtures (own dimension; own lookup table priced in dataset1's
CURR1) and families of operations (create, read back, update, read back, delete, one variant per addressing form of the
spec); `rtpe-qa recipe generate` writes `recipes/lifecycle-*.yaml` (never edit them). They keep going after a failed
step (fixture steps are critical), check 2xx responses against the spec (contract warnings, minus the differences
`catalog/verified-behavior.yaml` documents), and run every cleanup in reverse order. Verified live in qa2 on
2026-11-28: requests the services refuse by design are negative checks (e.g. lookup single-record updates for new
tenants, dimension node creation without the level in the URI); remaining failures are open product findings in
`catalog/verified-behavior.yaml`.

Dry run is the default. Exit codes: 0 ok, 1 checks failed, 2 a guard refused or a choice is needed (also: nothing covers
the requested combination; the planner prints the closest option).

External suites (k6 suite, legacy k6, Playwright) follow the same rules: credentials only through the child environment
(PRIVATE_KEY_PATH, or a token the agent requests), objects named with a new run tag (k6 suite RESOURCE_PREFIX, legacy and
Playwright CODE), the cleanup of every creator always runs at the end of the same invocation, deletes never run alone
and never with an earlier run's tag (`--run-tag` / `--code` only for steps that read), naming variables never come from
`--env`, bulk scripts never. Scripts and specs that cannot meet these rules (fixed object names, tenant-wide
configuration) are listed as blocked in `catalog/legacy-k6.yaml` and `catalog/executors.yaml` (still counted in the matrix
as existing coverage). The matrix is generated from code:
`docs/test-matrix.md` (summary per service x test type over the eligible operations, main gaps, exclusions,
per-operation detail).

## Layout

```
recipes/            functional / e2e scenarios (YAML); lifecycle-*.yaml are GENERATED (rtpe-qa recipe generate)
k6/                 load template driven by the agent
pipelines/          unified ADO pipeline
specs/              OpenAPI specs of the 6 services (source of truth for routes)
catalog/            realms, service accounts, datasets, services, observability, credentials, executors,
                    test-types (matrix columns), legacy-k6 (legacy scripts: guards, flows), suite-routes (GENERATED),
                    lifecycles (model of the generated lifecycle recipes), verified-live (GENERATED by rtpe-qa verified),
                    load-reads (model of the generated read workloads), perf-baselines (GENERATED by load --record-baseline),
                    approvals (scoped and one-time approvals), local-k6 (GENERATED by inventory --local-k6),
                    serving (GENERATED by route-check --record: the cluster behind each entrance, per origin),
                    route-check (markers, rates, windows and gates of the routing check)
components/         component manifests (YAML), one business action each
docs/               design.md (Spanish), test-matrix.md/.json (GENERATED by rtpe-qa matrix --write),
                    work-log-2026-11-28.md (the tools and coverage work), work-log-2026-11-30.md (re-verifications,
                    metadata, configuration and unit tools, currency codes), work-log-2026-12-01.md (server-side
                    comparison, tools for every eligible endpoint, load in qa1, routing check), agent-prompt.md (the spec)
.claude/skills/     the rtpe-qa skill: SKILL.md, references/ (GENERATED by rtpe-qa skill generate)
.mcp.json           the MCP server over the tools (rtpe-qa mcp)
src/rtpe_qa/
  tools/            the small tools: registry, sessions and ledger, tenant policy, resolver, runner, one module per service
  cli_tools.py      rtpe-qa tools, tool, session, plan-prerequisites, mcp, skill, ui
  mcp_server.py     MCP server (stdio) over the tools
  mcp_commands.py   MCP wrappers run_sweep, run_security, run_load (sanity/short/baseline), run_compare, run_route_check, run_quiet_check, run_leftovers, run_verified: the real CLI in a child process, same guards
  skill.py          skill references (generated) and the personal install (the user runs it)
  pause.py          realm write and load policy (qa1: smoke writes only; load allowed since 2026-12-01)
  routing.py        which cluster serves an entrance from where the agent runs (catalog/serving.yaml, origin local or ado)
  routecheck.py     rtpe-qa route-check: read-only marker burst, request counters of both clusters, verdict per service
  ui.py             Pronto UI suite for the Lookup page (installed Edge through Python Playwright)
  localsettings.py  key paths from the git-ignored rtpe-qa.local.yaml
  target.py         realm/tier/suite/service-account guards and host resolution
  auth.py           JWT-bearer token provider (key from PRIVATE_KEY_PATH only)
  http.py           the only HTTP sender; refuses to send while in dry run
  redact.py         redaction of tokens and paths
  openapi.py        index of the operations in specs/ (519), classification read/write/delete
  generic.py        GenericClient: call any operation through the guards
  coverage.py       coverage report and the endpoint x test-type matrix (executor registry)
  planner.py        rtpe-qa test: best existing executor per service/operation and test type
  jsscan.py         static analysis of k6/Playwright sources: operations each script calls
  inventory.py      snapshot of the external suites (catalog/suite-routes.yaml)
  legacy.py         legacy k6 scripts as guarded executors (flows, run tag, cleanups)
  manifests.py      component manifests: loading and validation
  schema.py         response validation and body skeletons from the specs
  sweep.py          read sweep with contract checks
  recipe.py         YAML recipes (functional/e2e) with guaranteed cleanup
  lifecycle.py      generator of the lifecycle recipes (catalog/lifecycles.yaml -> recipes/lifecycle-*.yaml)
  policy.py         operations excluded by rule (forbidden, tenant-wide, not served)
  security.py       security checks: service level (read-only) and per-operation auth probes
  leftovers.py      read-only leftover checks: objects carrying a run tag (never deletes)
  approved.py       approved cleanups: one leftover the user approved, deleted once (catalog/approved-cleanups.yaml)
  verified.py       verified live: latest live result per operation and executor, from the run reports
  load.py           k6 load profiles (k6/rtpe-load.js): plans, per-step gates, verification pass, baselines
  readload.py       generated read workloads: every eligible read endpoint per service and dataset (catalog/load-reads.yaml)
  executors.py      existing k6 suite and Playwright runners (sequences, run tag, cleanups)
  observe.py        degradation compare from Prometheus
  preflight.py      noise control
  report.py         run reports in runs/
  components/       health_check.py, lookup_probe.py, evaluation.py
  observability/    prometheus.py (direct or through the Grafana datasource proxy)
  doctor.py, cli.py, cli_more.py
tests/
```
