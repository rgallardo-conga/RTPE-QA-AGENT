# Additions to the RTPE ticket drafts (2026-12-02)

DRAFTS ONLY. Nothing has been posted to Jira or anywhere else. They add to the 10 drafts kept outside the repo
(`ticket-drafts-rtpe-findings.md` of the Copilot session). Evidence comes from `catalog/verified-behavior.yaml` and the run
reports under `runs/` (this machine only). Times are UTC. Test tenants only.

## 11. Lookup: GET /api/table (and the Pronto UI BFF GET /gateway/lookup) answers 500 for the Control Developers tenant

**Service:** lookup, Pronto UI BFF · **Tenant:** Control Developers (`16ec632f-7bb3-4b3d-8af8-d332088b9f2d`) · **Works in:**
RTPE-EC and RTPE-EC-3 (200), the Smoke Tests tenant (200), CompanyP (200, but 16.3 s) · **Since:** 2026-11-19, every attempt

**Steps to reproduce:** `GET /api/table` with a Control Developers token (qa2 hosts, POD or PODPPS; qa1 PODPPS hosts).

**Expected:** 200 with the tenant's tables.

**Actual:** 500 `There was an error processing your request. It has been logged (ID <error id>)`, under every consistency
level (HIGHEST, NORMAL, LOWEST) and with the metadata cache disabled, so it is deterministic. `GET /table/name/{name}` works.

| entrance | error id |
|---|---|
| lookup, staging PODPPS | `8d6bae96446775dd` |
| lookup, staging POD | `57febcdfeaa89bd0` |
| lookup, qa1s1 PODPPS | `0d0666e374560c10` |
| BFF, staging PODPPS | `dc1898ca60dabe22` |
| BFF, staging POD | `e89f564fe9a6b013` |
| BFF, qa1s1 | `855ff19bb7ffbf2f` |
| BFF, 2026-11-28 (qa1 and qa2) | `8b99755536be838e` |

Control Developers' requests are served by the qa1s1 cluster (namespaces `podppss1` / `pods1`) even through the staging
hosts: look the ids up in the qa1s1 logs.

**Lead (not confirmed):** the 2026-11-19 logs of lookup-service show failures to read the tenant's environment info from
the login portal for 7 other environments of the same tenant (`32196706-8140-4046-a3ba-3518881a5201`,
`8f42d140-45e6-40c9-a57f-0f0e4ff49af9`, `3c705fb0-c26d-4608-b043-94a2ee546816`, `34840127-4254-4c88-ab1b-db0160e6d302`,
`96b27e4c-301e-40aa-a2ee-0b3d3b20355f`, `3942d86b-0d88-40d7-a6c9-f732793e2c89`,
`80f1722b-28cc-40d0-9de2-9fe2f4a4fa83`). Listing tables may touch the metadata of environments that no longer exist in
the portal. CompanyP (400+ tables) answers 200 but slowly, so a timeout on the same path is also possible.

**Impact:** the lookup list and the Pronto UI lookup page are unusable for this tenant; tests that list tables skip it.

**Ask:** a stack trace for one error id, and whether those environments still exist.

---

## 12. UoM: GET /api/pop/uom/product/unit/search answers an intermittent 500 (low priority)

**Service:** uom · **Tenant:** Control Developers · **Seen:** 2 isolated sightings, not reproducible on demand

1. 2026-11-28 03:22, `q=<run tag>` (a term no product matches), 1.1 s, request `UOM-c60ee2b9ece0d1bc`.
2. 2026-12-01 about 18:56, no `q`, 1.2 s, request `UOM-86eb5d304e052344` (qa1 hosts, served by qa1s1 `podppss1`, run
   QA202612011856GQAS).

Neither reproduced right after: retries answered 200 in 0.4-1.0 s (five on 2026-12-01; `q=1`, `q=zzz` and others on
2026-11-28), and a 2.4 rps performance run that followed loaded the endpoint with no unexpected answer. Without a product
dimension the endpoint answers 400 `PRODUCT_DIMENSION_NOT_CONFIGURED`, which is documented.

**Ask:** look both request ids up in the uom logs; a transient failure of the product dimension lookup is the guess.

---

## 13. Question for the platform team: which cluster serves a request depends on the tenant

Not a service bug: an environment fact measured by request counters (`catalog/serving.yaml`, finding
`serving-cluster-depends-on-tenant`, confirmed 2026-12-02). From the QA agent's network, through the same qa2 hosts
(`<service>-pps.staging.proscloud.com` and the POD hosts), in the same hour:

- **Control Developers** requests are counted on the **qa1s1** cluster (`podppss1` / `pods1`), also through the staging hosts;
- **RTPE-EC** (three environments) requests are counted on **qa2usc** (`podpps` / `pod`).

Requests with no token, a malformed token or an unsigned JWT land on qa2usc for both tenants; a validly signed token for
another service follows its tenant. Evidence: route-check runs QA202612020239N9PK, QA202612020243APIV, QA202612020248YVVW,
QA202612020252OWX2 (RTPE-EC) and QA2026120202579SRR (Control Developers); the ratios of added GETs to sent GETs were 0.94-1.14.

**Questions:** is the routing by tenant intended? Which tenants run on which cluster? It matters for where logs and
error ids are found (the qa1s1 logs, not the staging ones, for Control Developers) and for load budgets.

---

## Proposed changes to the existing drafts (not applied)

- **Ticket 3** mixes two problems. Split it: (a) labels in a locale the dimension does not declare are accepted with 204 and
  dropped, and deleting such a label answers 500 instead of 404; (b) the dimension's own label delete answers 500 even with
  the locale declared (2026-12-02, qa2usc: `cf36fb43040afc8f`, `e27111226b1c25d9`, `92e3dabc4ee69683`; once on 2026-11-30:
  `3a80160b9eaefb40`), while the level, node and attribute label deletes answer 204.
- **Ticket 1:** say clearly that two currencies still exist (`QA202611272317CRRZ_C`, `QA202611281624WB5D_C1`), that four
  attempts failed on those two (4 of 4), and that 3 other deletes passed in 15.8-17.7 s.
- **Ticket 9:** the evidence is two failing runs in RTPE-EC-3 and one passing run in RTPE-EC. A third run in RTPE-EC-3 would
  settle whether it is that environment's data; it is not worth a separate pass.
- **Not a ticket:** `conversion-unit-category-account-gap` (403 CONV-000403 for every EC account and Control Developers; only
  CompanyP holds the privilege) is a permission of the test accounts.
