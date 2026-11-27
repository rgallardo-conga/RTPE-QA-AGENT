# RTPE QA Agent

Runs and analyzes tests for the RTPE services (Conversion, Dimension, Lookup, Evaluation), Pronto UI and UoM.
Read `CLAUDE.md` (rules) and `docs/design.md` (design, in Spanish) first. Catalogs live in `catalog/`.

## Setup (Windows, PowerShell)

```powershell
cd C:\Projects\Projects-Rafa\RTPE-QA-AGENT
uv sync
$env:PRIVATE_KEY_PATH = "C:\RAFA\pem\Staging\privatekey.pem"   # never commit or print it
uv run pytest                                                   # unit tests, no network
```

## Commands

```powershell
uv run rtpe-qa realms                                  # enabled realms: qa1 (= qa1s1, congacloud), qa2 (= staging, proscloud)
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
uv run rtpe-qa call --realm qa2 dimension createDimension --body '{"name":"<TAG>_D1"}' --run-tag <TAG> --live   # write: only run-tagged objects
uv run rtpe-qa coverage                                  # operations vs what the components exercise
uv run rtpe-qa coverage --uncovered --service evaluation
uv run rtpe-qa coverage --scan C:\Projects\Projects\tools\k6   # also grep k6/Playwright sources for routes (heuristic)

# Scenario toolkit (dry run by default; add --live to send)
uv run rtpe-qa sweep --realm qa2                         # every GET parameterizable from dataset1 + contract checks
uv run rtpe-qa recipe list
uv run rtpe-qa recipe run dataset1-functional --realm qa2 --live   # read-only functional checks (PMn = 7 x n)
uv run rtpe-qa recipe run negative-reads --realm qa2 --live        # 404s, no 5xx
uv run rtpe-qa recipe run e2e-mini --realm qa2 --live              # own run-tagged data in 4 services, always cleaned up
uv run rtpe-qa security --realm qa2 --live               # S1-S11 read-only security checks
uv run rtpe-qa preflight --realm qa2 --live              # noise control (exit 3 = inconclusive)
uv run rtpe-qa load --realm qa2 --profile sanity --workload evaluation-dataset1 --live
uv run rtpe-qa load --realm qa2 --profile b2bl3-10596 --live       # 29 -> 106 rps evaluation PODPPS
uv run rtpe-qa load --realm qa2 --profile spike --workload evaluation-dataset1 --rate 60
uv run rtpe-qa load --realm qa2 --profile soak --workload lookup-dataset1 --rate 5 --duration 4h
uv run rtpe-qa k6-suite high-evaluate --realm qa2        # existing k6 suite with the agent's target
uv run rtpe-qa k6-suite heavy-create --realm qa2 --service-account rtpe-ec2 --live
uv run rtpe-qa playwright verify --realm qa2 --service-account rtpe-ec --live
uv run rtpe-qa compare --realm qa2 --baseline 26h..24h --current 2h --urls   # browser mode: prints URLs, no token
uv run rtpe-qa compare --realm qa2 --baseline 26h..24h --current 2h --baseline-json b1.json --baseline-json b2.json --current-json c1.json --current-json c2.json
uv run rtpe-qa compare --realm qa2 --baseline 26h..24h --current 2h   # direct mode: needs PROM_TOKEN or GRAFANA_TOKEN
uv run rtpe-qa example lookup createTableMetadata        # body skeleton from the spec
uv run rtpe-qa coverage --scan C:\Projects\Projects\tools\k6 --scan C:\Projects\Projects\tools\playwright\RTPE-API-Test-Suite
```

Reports of live runs: `runs/<testid>/*.json|md` (git-ignored). ADO: `pipelines/rtpe-qa-agent.yml` (LIVE=false by default).
On Windows PowerShell 5.1 pass JSON with `--body-file` (it strips double quotes from arguments).

Generic client rules: reads (GET/HEAD and the allowlisted read-only POSTs in `catalog/generic-client.yaml`) work in any
resolved target. Writes and deletes need `--run-tag`, a safe realm, and objects whose names carry the tag (ids returned by
create calls are tracked as owned); anything on a cataloged dataset, bulk/tenant-wide (truncate, delete-all, cache clear) is
refused; tenant-wide changes (indexing, versions, configuration) need an EC account (qa2). Specs live in `specs/`.

Dry run is the default. Exit codes: 0 ok, 1 checks failed, 2 a guard refused or a service account must be chosen.

## Layout

```
recipes/            functional / e2e scenarios (YAML)
k6/                 load template driven by the agent
pipelines/          unified ADO pipeline
specs/              OpenAPI specs of the 6 services (source of truth for routes)
catalog/            realms, service accounts, datasets, services, observability, credentials, executors
components/         component manifests (YAML)
src/rtpe_qa/
  target.py         realm/tier/suite/service-account guards and host resolution
  auth.py           JWT-bearer token provider (key from PRIVATE_KEY_PATH only)
  http.py           the only HTTP sender; refuses to send while in dry run
  redact.py         redaction of tokens and paths
  openapi.py        index of the operations in specs/ (519), classification read/write/delete
  generic.py        GenericClient: call any operation through the guards
  coverage.py       coverage report (agent, sweep, optional source scan)
  schema.py         response validation and body skeletons from the specs
  sweep.py          read sweep with contract checks
  recipe.py         YAML recipes (functional/e2e) with guaranteed cleanup
  security.py       read-only security checks
  load.py           k6 load profiles (k6/rtpe-load.js)
  executors.py      existing k6 and Playwright suites
  observe.py        degradation compare from Prometheus
  preflight.py      noise control
  report.py         run reports in runs/
  components/       health_check.py, lookup_probe.py, evaluation.py
  observability/    prometheus.py (direct or through the Grafana datasource proxy)
  doctor.py, cli.py
tests/
```
