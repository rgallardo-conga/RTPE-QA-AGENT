# The agent's Azure DevOps pipeline

`rtpe-qa-agent.yml` runs any `rtpe-qa` test from an Azure DevOps agent, with the same guards as on the agent's computer.
The agent never creates, changes or queues anything in ADO: you register and run it.

## Why it matters: which cluster the requests reach depends on where they come from, and on the tenant

`rtpe-qa route-check` measured where the agent's requests land from the agent's computer, per tenant (read-only marker
bursts; added/sent = what the serving cluster's GET counters received over what was sent, per service):

| Entrance (hosts) | Tenant (accounts) | Served by | Runs (added/sent: conversion, dimension, evaluation, lookup) |
|---|---|---|---|
| qa2 PODPPS (`<service>-pps.staging.proscloud.com`) | Control Developers (control-developers) | qa1s1 podppss1 | QA2026120117306UCX (2026-12-01); QA2026120202579SRR (2026-12-02: 1.00, 1.00, 1.00, 1.14) |
| qa2 POD (`<service>.staging.proscloud.com`) | Control Developers | qa1s1 pods1 | QA202612011736R0QD |
| qa1 PODPPS | Control Developers | qa1s1 podppss1 | QA202612011741T2TW |
| qa1 POD | Control Developers | qa1s1 pods1 | QA202612011745GNXL |
| qa2 PODPPS | RTPE-EC (rtpe-ec, rtpe-ec2, rtpe-ec3: three environments) | qa2usc podpps | QA202612020239N9PK (1.00, 1.00, 1.05, 1.03), QA202612020248YVVW (1.00, 1.00, 1.00, 0.94), QA202612020252OWX2 (1.00, 1.00, 1.02, 1.03) |
| qa2 POD | RTPE-EC (rtpe-ec) | qa2usc pod | QA202612020243APIV (1.00, 1.00, 1.02, 1.04) |

The routing follows the tenant (verified-behavior `serving-cluster-depends-on-tenant`, confirmed 2026-12-02: in the same
hour, through the same qa2 hosts and with the same marker, RTPE-EC landed on qa2usc and Control Developers on qa1s1). So:

- qa2usc (PrometheusAKSQA2, where the daily qa2 loads run) can be validated from the agent's computer with the EC
  accounts (rtpe-ec, rtpe-ec2, rtpe-ec3), and load budgets for EC runs in qa2 are qa2usc's;
- this pipeline stays for the tenants that land on qa1s1 from the agent's computer (Control Developers) and for the
  pipelines' own conditions (the ADO agents' network, pools and setup, where the daily loads run).

The ADO agents' network may route differently again: on an ADO agent the agent's origin is `ado` (`TF_BUILD`), its
route check is recorded apart (`origins.ado` in `catalog/serving.yaml`), and until it is measured the budgets use the
realm's own cluster (qa2usc for qa2).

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
   `NAMESPACE=POD` (optionally `REALM=qa1`). Rehearse, then `LIVE=true`. Each run sends a read-only marker burst with
   the run's account (at most 2 min, at most 5 rps per service): dataset1 values for control-developers, items of the
   tenant's own lists for an account that holds no dataset (`SERVICE_ACCOUNT=rtpe-ec`: the routing follows the tenant,
   so measure each tenant you load with). It then reads the counters of both clusters, or warns when that agent cannot
   read them.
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
