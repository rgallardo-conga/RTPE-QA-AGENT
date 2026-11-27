# Components

One business action per manifest. The agent reads these to build a plan and resolve dependencies
(for example, an Evaluation method needs a Dimension, a Lookup and UoM or currency data first).

Manifest fields:
- name, service, description
- inputs / outputs
- requires: components or datasets that must exist first
- produces: what exists afterwards
- destructive: true if it deletes or overwrites
- prod_safe: true only if it is read-only or fully self-cleaning
- cleanup: component that undoes it
- executor: existing k6/Playwright script or Python client function that implements it

First components to write (from the specs and existing suites):
create_dimension, add_nodes_batch, create_lookup_table, load_lookup_records, create_link,
upsert_currency, upsert_currency_pair, create_uom_category, create_unit, create_pricing_method,
evaluate_price_items, update_price_items, health_check, clear_caches, delete_*.

Example: `health_check.yaml`.
