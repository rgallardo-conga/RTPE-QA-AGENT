# RTPE QA Agent

Goal: run any test (smoke, functional, e2e, load, soak, spike, security, UI) for the RTPE services
(Conversion, Dimension, Lookup, Evaluation), Pronto UI (BFF) and UoM, by composing existing
components and executors. Also: analyze degradations and find root cause of failures and B2BL3 tickets.

Read first: `docs/design.md`, then `catalog/*.yaml`.

## Rules (non-negotiable)
1. Rehearse first: DRY_RUN=true is the default. Show the resolved realm, cloud, tenant, environment and
   service account before any live run. Go live only with an explicit DRY_RUN=false.
2. Only realms listed in `catalog/realms.yaml`. Initial scope: qa1 (= qa1s1, congacloud) and qa2 (= staging,
   proscloud). Preview needs ALLOW_PREVIEW=true, prod needs ALLOW_PROD=true and an explicit user confirmation.
   In preview and prod always use the realm's own "RTPE Smoke Tests" service account and only smoke-type
   recipes; read-only realms get health_check only.
7. Pick the service account with `catalog/service-accounts.yaml`: it must hold the dataset the test needs.
   Default in qa1 and qa2: Control Developers / Rafael Gallardo (control-developers). If the default does not
   fit and more than one account is valid, show the candidates, recommend one and let the user choose.
   Heavy, destructive or disruptive suites (mass create/delete, dimension indexing, cache eviction, rate
   throttling) use an EC account (qa2 only), one per concurrent run.
3. Never write credentials (PEM, secrets, tokens) to the repo, chat, logs or reports. Redact before logging.
   Credentials come from an ADO secret/secure file or a git-ignored local PEM.
4. Cataloged datasets (`catalog/datasets.yaml`) are READ-ONLY. Read them and evaluate against them
   (smoke, load, performance, ...), but never delete, truncate, rename, update or overwrite them or anything
   inside them (nodes, lookup items, conversions): automated tests depend on them.
   The agent may write or delete only objects it created in the current run (their names carry the run tag
   `QA<yyyymmddHHMM><4 chars>`), only in `safe` realms, and always cleans them up. No bulk or tenant-wide
   deletes (truncate, delete-all, rename). Enforced in code by `rtpe_qa.protected.DataGuard`.
5. OpenAPI specs are a guide. `catalog/verified-behavior.yaml` wins when they disagree. When you find a new
   difference, add it there.
6. Prefer an existing executor (see `catalog/executors.yaml`) over writing a new test.

## Workflow
- Intent -> pick recipe/components -> check dataset exists (read-only) -> dry run -> run -> collect ->
  compare with Prometheus baseline -> report (what ran, where, result, evidence, next step).
- Degradation: isolate by component, vary one factor at a time (data size, concurrency, cache cold/warm).
- Ticket: reproduce, minimize payload, isolate dependency, compare with a known-good tenant, post findings,
  save as regression tagged with the ticket key.
- Noise control: preflight network probes and a control workload; if the control varies too much, mark the
  run inconclusive and repeat.

## Language
Reply to the user in the language they write in. Repo files are in English, except `docs/design.md` (Spanish).
