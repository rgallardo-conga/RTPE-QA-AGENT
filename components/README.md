# Components

One business action per manifest (layer L1 of `docs/design.md`). The agent reads these to build a plan and resolve
dependencies (for example, an Evaluation method needs a Dimension, a Lookup and UoM or currency data first), and
`rtpe-qa test` shows the business action of the operation it plans.

Manifest fields (all required):
- `name` (= file name), `service` (conversion, dimension, evaluation, lookup, prontoui, uom or `all`), `description`
- `operations`: keys `<service>.<operationId>` of `specs/` that the action sends
- `inputs` / `outputs`
- `requires`: components or cataloged datasets (`catalog/datasets.yaml`) that must exist first
- `produces`: what exists afterwards
- `destructive`: true if it deletes or overwrites (any DELETE operation makes it destructive)
- `prod_safe`: true only if every operation is read-only
- `cleanup`: the destructive component that undoes it (required when it writes and is not destructive)
- `executor`: the EXISTING executors that implement it, by kind (a string or a list):
  - `agent`: rtpe-qa command (`health`, `eval-smoke`, `probe-lookup`, `sweep`, `security`)
  - `python`: module of a Python component (`rtpe_qa.components.<name>`)
  - `recipe`: `<recipe>` or `<recipe>#<step id>` (`#<step id>.cleanup` for the step's cleanup call)
  - `load`: workload of `catalog/load-profiles.yaml`
  - `call`: `<service>.<operationId>` through the generic client (reach only, not a test)
  - `k6_modern`: scenario of `catalog/executors.yaml` (`k6_modern_runner.scenarios`)
  - `k6_legacy`: script of `catalog/legacy-k6.yaml` (path relative to `tools/k6`)
  - `playwright`: spec of `catalog/suite-routes.yaml` (`tests/api/e2e/<name>.spec.ts`)

`rtpe-qa components` lists them; `rtpe-qa components --validate` (and the unit tests) check every reference
against the code and the catalogs, and that each executor really sends one of the component's operations.
