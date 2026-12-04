# Additions to the RTPE ticket drafts (2026-12-03)

DRAFTS ONLY. Nothing has been posted to Jira or anywhere else. They continue `ticket-drafts-additions-2026-12-02.md`
(numbers 11 to 13). Evidence comes from `catalog/verified-behavior.yaml` and the run reports under `runs/` (this machine
only). Times are UTC. Test tenants only.

## 14. Evaluation: POST /method/id/{id}/values/supporting-info answers 500 EVAL-010500 in one environment (RTPE-EC-3)

**Service:** evaluation (`getGuidanceSupportInfo`) · **Environment:** RTPE-EC-3 of the RTPE-EC tenant (qa2, served by
qa2usc podpps) · **Works in:** RTPE-EC (same tenant and cluster) and Control Developers (qa1s1) · **Since:** 2026-12-02

**Steps to reproduce:** in RTPE-EC-3, create a method that reads a lookup table (both new, with a run tag), then
`POST /method/id/{id}/values/supporting-info`.

**Expected:** 200, as in the other two environments with the same chain.

**Actual:** 500 `EVAL-010500` ("An unexpected error occurred"), twice:

| error id | replay |
|---|---|
| `EVAL-7a7a144d7eb64689` | QA2026120213356NCQ |
| `EVAL-9e9f49e97c9e80bf` | QA202612021343QTMB |

The same steps answer 200 in RTPE-EC (run QA2026120213478KBB) and in Control Developers (QA202612011551Y3OW).

**Lead (not confirmed):** the data or configuration of the RTPE-EC-3 environment, not the cluster: the second EC
environment on the same cluster answers 200. Please look the two error ids up in the qa2usc evaluation logs.

**Impact:** the guidance supporting information of any method cannot be read in this environment. Low: test environment.

## 15. Pronto UI BFF: GET /gateway/lookup returns tables without `accessSequence` and `columns` (contract question)

**Service:** Pronto UI BFF (`getLookups`) · **Tenant:** RTPE-EC (qa2, served by qa2usc podpps) · **Seen:** 2026-12-02

**Steps to reproduce:** `GET /gateway/lookup` with an RTPE-EC token.

**Expected (spec):** every table carries `accessSequence` and `columns` (both required).

**Actual:** 200 with 42 tables. 10 of them carry only `id`, `name`, `createdBy`, `dynamic` and `singleRecordUpdate`.
Run QA202612021311AMIO (`rtpe-qa sweep --fixture ec_own`).

**Question for the BFF team:** make `accessSequence` and `columns` optional in the spec, or always return them? This is
the first contract check of this route that got a 2xx: Control Developers gets the known 500 there (draft 11).

**Impact:** a client that trusts the spec can fail on these tables. Low until the answer is known.

## Not drafted

- The 2026-12-03 WAF block of the Pronto UI suite (`Request Rejected`, trace id `BOT : 4331625962873019573`, headless
  automated Edge on `rtpe.staging.proscloud.com`) is a question for PROS Support, not a product bug: the UI suite is paused
  by the user's decision of 2026-12-03.
