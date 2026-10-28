# Retained graph contracts and deletion boundary

These dependencies remain because current graph execution uses them. None
selects, reconstructs or runs a legacy workflow execution model.

| Area | Current owner / reason retained |
|---|---|
| Graph interaction contract called `legacy` | `graph/decisions.py`, `decision_support.py`, compiler defaults and runner submission contracts. Omission selects the existing graph interaction protocol; decision-v1 is a separate graph protocol. Existing graph qualification/decision tests protect both. |
| Graph runner receipts and cache authority | `graph/boundary_types.py`, `projections.py`, `cache_authority.py`, runner recovery/runtime event models. Older graph receipt encodings still carry execution identity, quiescence and cache-access semantics. Removing them would alter supported graph recovery, independently of run-storage cutover. |
| Runner replacement | Config runner normalization, run repository and lifecycle service. A graph can retain an unavailable runner configuration; resume requires explicit operator replacement. Retired runner state is never selectable or dispatchable. |
| Worktree layout and ownership | `git/worktree.py` recognizes existing checkout paths; `workflow/worktree_mutations.py` supplies process-external ownership for graph finalization and shared Git operations. Resetting history does not remove checkouts. |
| Graph usage and clarification context | Canonical graph usage provenance, provider field semantics and compressed decision context remain supported. They do not hydrate legacy tasks/attempts or separate clarification database rows. |
| Review and metadata events | Run creation/deletion/configuration, worktree create/update/commit/merge, graph lifecycle obligations/runtime/submission audits, runner output/error, prune/test/conflict/revert receipts. Their live producers remain. |
| Offline evaluation artifacts | `graph/reliable_plan_evaluation.py` and the read-only `scripts/compare_carriers.py` comparison retain historical experiment labels/metrics. They have no operational database/journal ingress or execution backend; the paid live evaluation no longer creates that legacy control run. Historical refactor scripts likewise contain source-text examples, not callable legacy run services. |
| Constrained input guard fields | API creation, routine and global configuration retain a graph-only literal to reject stale supplied execution choices. Runtime/domain/database/responses/UI have no mode discriminator or legacy branch. |

Removed: retirement list and all operational predicates; legacy run snapshots;
old journal envelopes and adoption debt; step/task/attempt/checklist/fan-out and
legacy lifecycle event families; legacy oversight replay; clarification ORM
storage; direct production save/delete/inverse reconstruction helpers; retired
activity signal aliases/acknowledgement; dead reset commands; legacy recovery,
manual-skip and carrier-selection UI; historical row/reopen lifecycle guesses;
legacy cleanup tooling and live evaluation control.

Obsolete tests were removed alongside graph-only refusal/current graph coverage,
as recorded in the Builder reports. Generic store/projector tests now use
supported metadata events. Query fixture writes are test-only and do not expose
application mutation APIs. Current graph commands, public API/CLI and disposable
browser flows supply product proof independently.
