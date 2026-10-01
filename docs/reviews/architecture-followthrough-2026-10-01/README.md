# Architecture decisions and implementation — 1 October 2026

The changes are in the isolated `codex/architecture-recovery-followthrough`
worktree. They are not deployed or merged, and no running database was changed.
All required gate components passed: 6,437 default tests (four skips), 156 graph
qualification tests and 513 UI tests, plus lint, types and architecture-boundary
checks. The [requirement ledger](ledger.md) records acceptance and exact receipts.

| Decision | Result |
| --- | --- |
| F01 — current graph only | Detail, digest, activity and execution history use canonical graph facts. Removed obsolete attempt-log UI/contracts and legacy metric fallback. Missing evidence remains unavailable; captured zero cost remains zero. |
| F02 — stable Agent IDs | Routine bindings and compiled nodes refer to IDs. Renames preserve prompt/profile binding; missing IDs fail explicitly. Factory IDs are stable and bootstrap preserves edited defaults. |
| F03 — stable task ownership | Saved step/task keys identify owners; labels are editable. Opaque region IDs derive from a lossless tuple. Compiler, dynamic admission, clarification, progress and UI share explicit ownership. Ambiguous generated node IDs are rejected before seeding. |
| F04 — task profile first | Task specification profile overrides Agent profile; the selected runner's defaults resolve the model. Sealed reliable-plan assignments retain their authority. |
| F05 | Deferred as requested. |
| F06 — root only | Recovery confirms the exact reported root has exited. Unknown or incomplete identity refuses reuse. Descendants are outside this change. |
| F07 — remove experiment | Deleted the unused central error hierarchy and its demonstration tests. Current domain/API error responses remain. |

No migration code was added. Existing installations need an inspected operational
cutover of editable bindings/default records before using this code. Old compiled
name-bound execution state is not silently reinterpreted. Disposable projection
checkpoints use schema 26, and maintained graph read contracts use revision 11.

## F08: what connected nodes must agree on

A completed worker is eligible to supply a verifier, but completion alone is
insufficient. Its exact accepted candidate must match the consumer's edge, input
port and provenance. The verifier's report must refer to that candidate. Final
run completion additionally requires the accepted-tree commit receipt. These are
different contracts, so their status predicates cannot safely be collapsed into
one terminal-state check.

The [connected analysis](connected-analysis.md) explains eight interacting cases,
with a diagram and source owners. Three persisted public-command probes covered
ordinary completion, accepted late completion after uncontested expiry, and
rejection after replacement work took ownership. They demonstrated no new
connected-node inconsistency within that scope. They do not exhaust recovery,
dynamic topology, or rebinding-policy combinations.

## F09: quantified benefit

A narrow artifact-routing value would change six signature declarations and
remove one import. By itself it saves **zero queries and zero hydrations**.
Adding a three-column read in place of a 40-column Run read saved **0.12–0.19 ms
median, about 7–9% of that local read stage**, across two small SQLite fixtures.
There was no demonstrated endpoint or tail-latency improvement. No broad
reference refactor or query optimization was implemented. Reproducible counts,
query predicates, sample sizes and results are in the connected analysis.

## What the finding count means

Nine findings do not establish architectural strength. The first review was
bounded, and deeper product-path validation found further ID collisions,
same-patch ownership disagreements, and a historical process-recovery gap.
Small code changes can repair consequential contract failures.

The tested graph core has useful explicit boundaries: command/event ownership,
immutable projections, lease and candidate provenance, staged completion, and
accepted-tree finalization. The evidence supports those particular boundaries,
with residual integration weaknesses; it does not justify a general architecture
score or an exhaustive-correctness claim.

## Evidence

- [F01 implementation](readback-builder.md) and [F02/F04 implementation](identity-profile-builder.md).
- [F03 implementation](task-identity-builder.md) and [F06/F07 implementation](process-errors-builder.md).
- [Independent F01/F03 validation](readback-identity-validation.md).
- [Independent F02/F04/F06/F07 validation](identity-process-validation.md).
- [Connected semantics, measurements and review limits](connected-analysis.md).
- [Requirement ledger and final gate](ledger.md).

All product probes used disposable Git/SQLite state, real subprocesses or
injected scripted collaborators. No paid model run was used. Test counts from
overlapping focused selections must not be added together.
