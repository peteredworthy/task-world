# Frozen evaluation Builder pass1

Working branch: `codex/real-model-qualification` in the existing isolated cutover
checkout. No model transport, live persistence or main-checkout Git operation.

## Contract implemented

- Server-owned five-case fixtures contain exact committed task files, batch
  identities/dependencies, output bytes/modes, and explicit controlled correction,
  amendment and verifier-negative stimuli. Every measured phase receives the
  same task; no hidden scripted setup prefix is counted as model work.
- Task text includes the exact protected batch commands. Commands use isolated
  Python and absolute server-owned code, outside the writable candidate checkout.
- GET `/api/runs/reliable-plan-evaluation/manifest` exposes the frozen card and
  file/routine/oracle fingerprints. POST `.../preflight` validates exact clean
  repository inputs and the unchanged explicitly selected model arm, runs the
  canonical decision-v1 deterministic qualifier once, then issues five distinct
  normal qualification grants plus one fixed evaluation batch and five case
  grants. The four-hour batch clock starts after deterministic qualification.
- Ordinary POST `/api/runs` consumes both grants and binds the exact routine,
  config/limits, arm, protected commands, source tree and inputs. Public callers
  cannot supply the private capability. Regular authority must match the current
  decision-v1 schema/compiler/manifest; a legacy qualification cannot downgrade it.
- Tagged evaluation authority reuses the grant table without a schema change.
  Evaluation case owners use `rpe-run:<run_id>` because regular grants already
  occupy the table's unique real-run owner key. The exact five single-use case
  references prevent replay; canonical sibling events expose batch starts and
  rejections across restart. Runtime Builder integrates deadline/admission checks.
- Physical input inventory rejects ignored extras and symlinked inputs. Root
  owns worktree preparation: new manager-created checkouts alone record exact
  `.worktree-manifest.json`/`.claude/settings.local.json` hashes; reused checkouts
  validate those receipts. Optional local routine/scaffolding copy is excluded
  from frozen cases rather than admitted through a wildcard metadata directory.
- GET `.../results/{run_id}` reads canonical records, graph lifecycle and exact
  Git objects. It checks accepted final-tree receipts, causal correction and
  replacement-plan verification, predecessor input binding, and exact negative
  candidate/F/escalation evidence. Read-only result inspection remains possible
  after admission deadline expiration.

## Red / green evidence

- Initial real API counterexamples: manifest404 and forged private marker201;
  both failed the intended acceptance assertions before implementation.
- Focused suite now **4 passed** in0.78s: manifest, forged-capability refusal,
  Git-ignored unfrozen input refusal, unavailable frozen model arm refusal.
- Independent Validator reproduced source ignored-file and broad metadata holes;
  filesystem inventory and exact generated-metadata receipts replace exclusions.
- Independent Validator found a UNIQUE grant-owner collision. The first full
  public-path probe independently reproduced it after successful canonical
  qualification: `/private/tmp/qualification-five-case-probe-20261112-1.log`.
  Namespaced evaluation owners correct it without changing the schema.
- Independent Validator also found that a legacy rpq grant could downgrade a
  frozen decision-v1 case. Create and every later authority read now require
  exact current decision-v1 qualification facts.
- Independent protected-command probes establish: correction defect fails,
  repaired bytes pass; negative weak batch check passes the defective candidate
  while full acceptance fails; candidate `pydantic.py` cannot shadow protected
  imports under isolated Python. These support check boundaries, not Q4 alone.

## Product proof and outstanding validation

The public standalone command is:

```sh
PATH="/private/tmp/task-world-qualification-venv/bin:$PATH" \
UV_CACHE_DIR=/private/tmp/task-world-uv-cache \
uv run --no-sync python examples/evaluation/qualify_frozen_cases.py \
  --workspace /private/tmp/qualification-final-api-proof-20261112-v2
```

It prepares real repositories, calls manifest/preflight/create/start through HTTP,
executes production SignalConsumer/GraphRunDriver with injected scripted phase
collaborators, and calls the independent result endpoint for all five cases.
The second probe completed single/dependent cases, then correctly refused its
correction report because the report route looked up file-state records in the
output-record map. The correction uses the public `file_state_records_view`.
The third coherent probe exited0:
`/private/tmp/qualification-five-case-probe-20261112-3.log`. Its five protected
case oracles passed: single7starts, dependent10, correction10, amendment9,
negative7; **43 starts /0 rejections /0 remaining owners**, with four completed
cases and the expected paused negative. Invalid config422, valid retry201 and
consumed replay409 were observed. Exact input/grant and case evidence persists
in that workspace's `prepared-bundle.json` and `case-results.json`.

## Pass2 corrections from independent review

The first coherent source is preserved as evidence, but is not the final Q4
acceptance. Independent review demonstrated that merely matching product names
inside a grade-F reason could admit an unrelated outage finding. Four pure
counterexamples failed before correction. Frozen fixture protocol2 now requires
an exact structured product-mismatch diagnostic (kind/path/expected/observed),
validated with strict Pydantic data, duplicate-key refusal, and independently
checked exact candidate Git objects. The new fixture/oracle fingerprint
deliberately supersedes the first proof's card identity.

Batch ownership is explicit and durable without schema changes:

- Canonical manifest order wins over caller preparation order. Manual start and
  resume, worktree preparation, dispatch and callbacks all require previous
  server-recorded passing case verdicts. Already settled cases cannot restart.
- POST `.../results/{run_id}/record` accepts no caller correctness fields. It
  computes the protected oracle in an atomic SQLite transaction and binds the
  immutable verdict to case/run/graph position/accepted tree/card/oracle identity.
  A failed settled verdict latches a durable batch stop; mid-execution or
  incomplete resource settlement returns409 without recording a verdict.
- GET `.../batches/{reference}/results` reports exactly five members, canonical
  aggregate usage, and distinct incomplete/passed/failed outcomes after restart.
- The public no-model probe now records each successful verdict before advancing,
  checks out-of-order start and unsettled recording refusal, then exercises an
  adversarial second batch whose correction phase skips the required fault.
  Correct final bytes without correction provenance must produce a failed oracle
  and stop the following model case, including through a fresh application.

The result API no longer uses a process-local registry as HTTP truth. Runtime
Builder is adding the durable resource settlement receipt and independent exact
reported-root observation helper; the protected case oracle and settlement POST
consume that helper. Missing/unknown resource proof cannot qualify a case.

No Q3/Q4/Q5 row is claimed finally validated until the revised public proof,
independent counterexamples and required gates pass. The graph-qualification test
invokes the same public helper and labels results scripted infrastructure proof.

## Final frozen public proof — green

The revised standalone command above exited0. The fixed five-case batch has
**43 runner starts,0 rejected answers,0 remaining owners**, and all five protected
case verdicts pass: single7, dependent10, correction10, amendment9, negative7.
Four runs completed; the verifier-negative run paused for its exact substantive
failure. No model transport ran. The batch's five server-computed immutable
verdicts advanced in canonical order and aggregate readback reports `passed`.

A second batch deliberately completed correction with correct final bytes but
without the required failed-candidate/repair lineage. Its protected verdict
failed, latched the batch stop, and the following ordinary start returned422
both before and after a fresh application instance. A third batch cancelled a
real Event-held worker through the ordinary API, confirmed physical settlement,
recorded a failed verdict, and latched the batch stop. Mid-execution/DRAFT
settlement returned409 without poisoning the batch.

The probe also demonstrated: reversed caller source order cannot change case
order; out-of-order start422; altered config422 then exact same grants201;
consumed replay409; changed Agent prompt/profile or missing Agent each refuses
start422. An Agent rename remains valid. The frozen instruction map covers
`default-planner`, `default-builder`, `default-verifier` over stable ID,
`system_prompt`, and `model_profile`, excluding display labels and timestamps.
No authority path silently seeds a missing Agent.

Artifacts in `/private/tmp/qualification-final-api-proof-20261112-v2/`:
`prepared-bundle.json`, `case-results.json`, `stopped-batch.json`,
`cancelled-batch.json`; complete log is the workspace path plus`.log`.
The six-file source manifest is
`/private/tmp/qualification-frozen-source-20261112-v2.json`; all hashes still
match after proof. Oracle identity covers fixture/oracle source, the case result
route, resource settlement helper, OS identity observer, and strict workflow
resource models. Card digest:
`sha256:63109dae268d915950d12f6da7bcf2b5c776cc62c1d6cae38fa0762207edc5c3`.
Oracle digest:
`sha256:b0802ae0353816a353694664f4ce8ba0c093e6edfd19839e5eacdb48820e8947`.

Focused regressions:12passed. Scoped strict Pyright0errors/warnings, Ruff and
formatting pass. Independent review and the required whole-source gates are
owned by root and remain the final acceptance step.
