# The agent's Azure DevOps pipeline

`rtpe-qa-agent.yml` runs any `rtpe-qa` test from an Azure DevOps agent, with the same guards as on the agent's computer.
The agent never creates, changes or queues anything in ADO: you register and run it.

## Why it matters: which cluster the requests reach depends on where they come from, and on the tenant

`rtpe-qa route-check` (2026-12-01, control-developers) measured where Control Developers' requests land from the agent's
computer:

| Entrance (hosts) | Served by | Run |
|---|---|---|
| qa2 PODPPS (`<service>-pps.staging.proscloud.com`) | qa1s1 podppss1 | QA2026120117306UCX |
| qa2 POD (`<service>.staging.proscloud.com`) | qa1s1 pods1 | QA202612011736R0QD |
| qa1 PODPPS | qa1s1 podppss1 | QA202612011741T2TW |
| qa1 POD | qa1s1 pods1 | QA202612011745GNXL |

So Control Developers' live results so far ran on the qa1s1 cluster. RTPE-EC's requests through the same qa2 PODPPS
hosts landed on qa2usc instead (QA202612020143DZMO, 2026-12-02: verified-behavior `serving-cluster-depends-on-tenant`),
so qa2usc (PrometheusAKSQA2, where the daily qa2 loads run) is reachable from this computer for at least one tenant, and a
measurement holds only for the tenant it was made with. The ADO agents' network may route differently again: on an ADO
agent the agent's origin is `ado` (`TF_BUILD`), its route check is recorded apart (`origins.ado` in
`catalog/serving.yaml`), and until it is measured the budgets use the realm's own cluster (qa2usc for qa2).

## Register it (once)

1. Put this folder in a git repository the ADO project can read. Use the project where the daily qa2 loads run
   (`pronto-azure-devops/azure-devops/pipelines/load-testing/qa2usc`): its pools and the secure file already exist
   there.
2. Pipelines > New pipeline > your repository > *Existing Azure Pipelines YAML file* > `/pipelines/rtpe-qa-agent.yml`,
   then *Save* (not *Run*).
3. On the first run, authorize what it asks for:
   - the agent pool (parameter `POOL`): `azure-docker-amd64-v2` (pros org), `build-tools-v2` (conga org) or
     `microsoft-hosted`. Only the first two run in the network of the daily loads;
   - the secure file `privatekeyqa.pem`. It must hold the private key of the service account the run uses (default:
     control-developers); a key of another account fails when the token is requested;
   - the variable group `rtpe-qa-agent-observability` (optional): read-only `PROM_TOKEN` / `GRAFANA_TOKEN` for the
     Prometheus reads (analysis and comparison).
4. What the agent needs: Python 3.12 or internet access for uv to install it; PyPI (or a mirror set through
   `UV_INDEX_URL`); k6 on the agent, Docker with access to `K6_IMAGE` (the k6 image the daily loads use), or GitHub.
   The setup (`steps-setup.yml`) tries them in that order. It has not run on these pools yet: the first run may need
   small fixes there.

## Run it

Always rehearse first: `LIVE=false` (the default) prints the plan and sends nothing. Avoid weekdays 08:00-09:30 UTC
(CompanyP's daily runs) and the qa2 load schedule (`catalog/pipelines.yaml`).

1. **Which cluster serves each entrance from ADO.** `TEST=route-check`, `REALM=qa2`, `NAMESPACE=PODPPS`, then
   `NAMESPACE=POD` (optionally `REALM=qa1`). Rehearse, then `LIVE=true`. Each run sends a read-only marker burst on
   dataset1 with control-developers (at most 2 min, at most 5 rps per service). It then reads the counters of both
   clusters, or warns when that agent cannot read them.
   - Download the `rtpe-qa-report` artifact and copy its `ado-<BuildId>` folder into `runs/` on the agent's computer.
   - There, run `uv run rtpe-qa route-check --analyze ado-<BuildId> --record`. It only reads Prometheus and records the
     result under `origins.ado` in `catalog/serving.yaml`.
   - Commit and push that file, so the next ADO runs use the measured cluster's budgets.
2. **Short read loads.** One service per run:
   - plan: `TEST=load-plan`, `LOAD_SERVICE=<service>` (endpoints, rates against the serving cluster's budget);
   - load: `TEST=load`, `PROFILE=short`, `LOAD_SERVICE=<service>`, `LIVE=true` (5 min at the p95 rate);
   - performance: `TEST=load`, `PROFILE=baseline`, `DURATION=4m`, `LOAD_SERVICE=<service>`, `LIVE=true`.

   Each run stays at 5 minutes or less (control-developers' limit). Keep `ALLOW_LONG=false` unless the user asked for a
   long test. After a live load, a read-only step compares the window with the day before on the serving cluster.
3. **Record.** Copy the `ado-<BuildId>` folders into `runs/`, then run `uv run rtpe-qa verified --record` and
   `uv run rtpe-qa matrix --write`. The matrix shows the results under the cluster that served them ("Verified live per
   serving cluster"), with origin `ado`.
