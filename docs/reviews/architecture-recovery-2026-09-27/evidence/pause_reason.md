# `pause_reason` evidence catalogue

Source: `grep -rn pause_reason src ui/src scripts | grep -v __pycache__` — 179 matches, ~37 files.
Raw grep output saved at `pause_reason_raw.txt` in this same directory (numbered 1-179; referenced below as `L<n>`).

## Per-site table (grouped by file; literal-bearing / control sites in detail, boilerplate type-decl lines summarized)

### Type declarations (WRITE-adjacent field decls, no literal, `both`/`unknown` mode)
| file:line | kind | value | mode | function/class |
|---|---|---|---|---|
| graph/commands/lifecycle.py:115,141 | WRITE(decl) | dynamic (field decl) | graph | `GraphContinuationFacts`/`Decision` |
| state/models.py:384 | WRITE(decl) | dynamic; comment cites `"agent_died"`,`"manual_pause"` | both | `Run` |
| workflow/service.py:239,250,1306,1420 | WRITE(decl) | dynamic | both | dataclass/method params |
| workflow/legacy_policy.py:200,224,403,445 | WRITE(decl) | dynamic | legacy | fact/decision models |
| workflow/commands/run_lifecycle.py:110 | WRITE(decl) | dynamic | both | command model |
| workflow/commands/step_gates.py:33,95 | WRITE(decl) | dynamic | legacy | fact/result models |
| workflow/events/types.py:40,586 | WRITE(decl) | dynamic | both | event payload models |
| db/orm/models.py:39 | WRITE(decl, ORM column) | `String, nullable=True` — **untyped** | both | `RunModel` |
| api/schemas/runs.py:226,318,433 | WRITE(decl) | dynamic | both | API response schemas |
| graph_runtime/lifecycle_view.py:48 | WRITE(decl) | dynamic | graph | `GraphRunLifecycleView` |
| ui/src/types/runs.ts:132,183 | WRITE(decl) | `string \| null` | both | `RunResponse`/similar |
| ui/src/types/recovery.ts:14 | WRITE(decl) | `string \| null` | both | recovery type |

### Literal WRITES (kind=WRITE, real assignment of a literal string)
| file:line | value | mode | function |
|---|---|---|---|
| legacy_policy.py:749 | `"recovered"` | legacy | `decide_legacy_run` (RECOVER_TO_TASK) |
| legacy_policy.py:761 | `reason` = `context.reason or facts.pause_reason` (dynamic, passthrough-or-refresh) | legacy | `decide_legacy_run` (PAUSE refresh) |
| legacy_policy.py:772 | `context.reason or "manual_pause"` | legacy | `decide_legacy_run` (PAUSE/RUNNER_LOST, from ACTIVE/STOPPING) |
| legacy_policy.py:782 | `reason` (dynamic) | legacy | `decide_legacy_run` (REFRESH_PAUSE) |
| legacy_policy.py:792 | `"worktree_setup_failed"` | legacy | `decide_legacy_run` (WORKTREE_SETUP_FAILED) |
| legacy_policy.py:803 | `"worktree_reset_failed"` | legacy | `decide_legacy_run` (WORKTREE_RESET_FAILED) |
| legacy_policy.py:290-297 (`pause_reasons` dict) | `"awaiting_approval"`, `"awaiting_user_input"`, `"fan_out_orphaned"`, `"no_actionable_tasks"`, `"server_shutdown"`, `"unexpected_error"`, `"executor_exited"`, `"executor_not_started"` | legacy | `decide_legacy_runtime_observation` |
| legacy_policy.py:317 | `"all_steps_complete_but_active"` | legacy | `decide_legacy_runtime_observation` |
| status_mutations.py:204 | `None` (clears) | legacy | manual-skip resume path |
| run_lifecycle.py:526 | `cmd.pause_reason` (dynamic, from caller/API) | both | run-lifecycle command apply |
| engine/transitions.py:615,1621 | `run.pause_reason` / `decision.pause_reason` (passthrough) | both | `transitions` |
| graph_driver.py:199 | `reason: str = "graph_paused"` (default param) | graph | `_apply_pause` |
| graph_driver.py:832 | `"graph_driver_crashed"` | graph | driver crash handler |
| signals/consumer.py:2295 | `"graph_driver_crashed"` | graph | consumer |
| lifecycle_view.py:326 | `pause_diagnostics[0] or "graph_paused"` | graph | `GraphRunLifecycleView` builder |
| runners/runtime/monitor.py:330 | `"agent_not_running_on_startup"` | legacy | agent monitor |
| api/routers/tasks.py:987 | `"requirement_escalated"` (in dict returned to caller, not directly ORM but documents the value the engine writes) | both | escalation endpoint |
| workflow/engine/engine.py:259 (docstring) | `"requirement_escalated"` | both | documents write elsewhere |

### READ_CONTROL sites (value changes control flow / admission / CAS)
| file:line | value(s) compared | mode | function |
|---|---|---|---|
| graph/commands/lifecycle.py:170,224 | `facts.pause_reason in CLARIFICATION_PAUSE_REASONS` = `{awaiting_user_input, awaiting_clarification, parent_awaiting_user_input, parent_awaiting_clarification}` | graph | `decide_graph_continuation_request/delivery` |
| workflow/service.py:1347,1461 (CAS guard) | `run.pause_reason != expected_pause_reason` | both | pause/resume application (optimistic concurrency) |
| legacy_policy.py:324 | `== "executor_not_started"` | legacy | `decide_legacy_executor_entry` |
| legacy_policy.py:514 | `!= "manual_gate"` | legacy | `decide_manual_gate_skip` |
| legacy_policy.py:756,777 | `reason == facts.pause_reason` (no-op detection) | legacy | `decide_legacy_run` |
| legacy_policy.py:468 | `facts.pause_reason is not None` → reject rearm | legacy | `decide_manual_skip_continuation_delivery` |
| legacy_policy.py:877 | `manual_gate.pause_reason != facts.pause_reason` | legacy | `available_legacy_run_actions` |
| legacy_policy.py:898 | `not in {"awaiting_user_input","awaiting_clarification","parent_awaiting_user_input","parent_awaiting_clarification"}` → reject | legacy | `decide_legacy_clarification_continuation` |
| step_gates.py:76 | `in {"waiting_for_approval","awaiting_approval"}` → sets `resume_run=True` | legacy | `decide_step_human_approval` |
| step_gates.py:155 | `RunModel.pause_reason == run.pause_reason` (CAS predicate in UPDATE) | legacy | `handle_record_step_human_approval` |
| clarifications.py:51-60 | `reason.removeprefix("parent_") in {"awaiting_user_input","awaiting_clarification"}` | both | `_is_clarification_pause_reason` (gates auto-resume) |
| app.py:45-69 | `reason.removeprefix("parent_") in {"server_shutdown","executor_not_started"}` | legacy (startup) | `_is_startup_recoverable_pause_reason` |
| routers/runs.py:1331 | `!= "agent_not_running_on_startup"` | both | resume/recovery gate |
| lifecycle_view.py:167 | `== "graph_operator_reopen"` → sets `historical_reopen_marker` (controls visible error text) | graph | `GraphRunLifecycleView` builder |
| mcp/tools.py:305,344 | `in ("requirement_escalated","awaiting_clarification")`, `== "requirement_escalated"` → short-circuits agent tool submit/grade as no-op success | both | `_submit`, grade handler |
| ui/src/components/dashboard/RunDetail.tsx:141,143(orig 318,665) | `!== 'manual_pause'`, `=== 'requirement_escalated'` → controls which UI block renders | both | `RunDetail` render |
| scripts/monitor_and_answer.py:130,159 | `"user" in pause_reason.lower()`, `not pause_reason` | n/a (ops script) | polling loop control |

### READ_DISPLAY / PASSTHROUGH (serialization, logging, evidence text, UI messages)
All remaining sites: `cli/runs.py:589-590`, `workflow/service.py:1994,2015,2041,4164,4191,4203,4228-4239,5181` (event payload passthrough), `signals/consumer.py:1424,1554,1623,1643,1678-1705`, `signals/runtime.py:403`, `db/access/repositories.py:329,478`, `db/projections/run_state.py:206-598` (SQL column read/write for projection table, PASSTHROUGH), `api/routers/runs.py:543,594,1316,1604`, `api/presenters/evidence_digest.py:366-472` (`f"pause_reason:{pause_reason}"` blocker string), `graph_runtime/lifecycle_acceptance.py:466`, `phase_handler.py:222` (log only), `ui/src/lib/pauseReason.ts` (display map), `ui/src/components/**/__tests__/*` (test fixtures), `scripts/run_phase1_planning_experiment.py`, `scripts/run_phase2_oversight_loop.py`, `scripts/run_evidence_standardization.py`, `scripts/evaluate_phase1_oversight.py` (offline HTML/report generation, READ_DISPLAY).

### Meta / enforcement (static-analysis guard scripts, not runtime)
`scripts/check_graph_lifecycle_boundaries.py:119,160,176` and `scripts/check_transition_ownership_boundaries.py:69,83,194` — AST guards asserting only specific modules mutate `RunModel.pause_reason`/`.status`. Not app control flow, but the closest thing to enforcement this field has.

---

## 1. Distinct literal values

| value | writers (files) | control readers (files) | flag |
|---|---|---|---|
| `manual_pause` | legacy_policy.py:772 | RunDetail.tsx (suppress display only, not real control), legacy_policy comment | display-only reader; no true control reader |
| `recovered` | legacy_policy.py:749 | — | **written, never read for control** (only passthrough/display) |
| `worktree_setup_failed` | legacy_policy.py:792 | — | written, no control reader |
| `worktree_reset_failed` | legacy_policy.py:803 | — | written, no control reader |
| `awaiting_approval` | legacy_policy.py:291 (dict) | step_gates.py:76, pauseReason.ts | consistent |
| `awaiting_user_input` | legacy_policy.py:292 | lifecycle.py:170/224 (graph, via CLARIFICATION_PAUSE_REASONS), legacy_policy.py:898, clarifications.py:60, mcp/tools.py | consistent (see §2 nuance) |
| `awaiting_clarification` | *(not found as a literal WRITE anywhere in src — only ever a member of comparison sets and UI/comment text)* | lifecycle.py:170/224, legacy_policy.py:898, clarifications.py, mcp/tools.py:311 | **compared/read in 4+ places, never written as a literal in src** — likely written only via a dynamic/legacy-synonym path (comment at clarifications.py:36-38 calls it "historical/legacy synonym") not caught by static grep of literal writes; worth confirming no live writer exists |
| `fan_out_orphaned` | legacy_policy.py:293 | pauseReason.ts (display) | no control reader other than the writer's own dict |
| `no_actionable_tasks` | legacy_policy.py:294 | pauseReason.ts (display) | no control reader |
| `server_shutdown` | legacy_policy.py:295 | app.py:66 (`_is_startup_recoverable_pause_reason`), pauseReason.ts | consistent |
| `unexpected_error` | legacy_policy.py:296 | pauseReason.ts | no control reader |
| `executor_exited` | legacy_policy.py:297 | — | written, no reader at all (not even display map has exact key `executor_exited`) |
| `executor_not_started` | legacy_policy.py:298 | legacy_policy.py:324 (`decide_legacy_executor_entry`), app.py:66 | consistent |
| `all_steps_complete_but_active` | legacy_policy.py:317 | pauseReason.ts | no control reader |
| `manual_gate` | (set via `context.reason` param, not a grep-visible literal — set by caller of `decide_legacy_run` PAUSE action) | legacy_policy.py:514, step_gates? (indirectly), pauseReason.ts | control reader exists but writer is indirect/dynamic — could not confirm a literal write site in the 179 lines |
| `waiting_for_approval` | **none found in src** | step_gates.py:76, pauseReason.ts:29 | **dead/contradicted: compared and displayed but never written anywhere in `src`** |
| `requirement_escalated` | tasks.py:987 (returned in API dict; actual ORM write happens via engine.py comment / elsewhere not captured verbatim as literal in the grep, only documented) | mcp/tools.py:305,344; RunDetail.tsx:665 | control reader confirmed; writer path is indirect (docstring at engine.py:259 says engine writes this) |
| `graph_operator_reopen` | **none in src** (only set directly on ORM rows inside 4 test files, and referenced by name inside `scripts/check_graph_lifecycle_boundaries.py`'s guard list) | lifecycle_view.py:167 (READ_CONTROL, gates `historical_reopen_marker`) | **flag: compared in production control flow but never written by any production code path** — appears to be a marker intended for an out-of-band/manual DB operation, or a not-yet-wired write path |
| `graph_paused` | graph_driver.py:199 (default param), lifecycle_view.py:326 (fallback) | — | fallback/default value, no dedicated reader beyond generic display |
| `graph_driver_crashed` | graph_driver.py:832, signals/consumer.py:2295 | pauseReason.ts is missing this key → falls to generic `Paused (graph_driver_crashed)` string (test at ManualGatePanel.test.tsx:246 asserts exactly that fallback text) | display-only, works as designed via fallback |
| `agent_not_running_on_startup` | runners/runtime/monitor.py:330 | routers/runs.py:1331, app.py (explicitly *excluded* from startup-recoverable set), pauseReason.ts | consistent |
| `no_executor_running` | *(not found as literal write in the 179 lines — likely written elsewhere via a variable)* | pauseReason.ts:6 (special-cased before the generic map) | reader present, no confirmed literal writer in this grep set |
| `parent_*` family (`parent_awaiting_user_input`, `parent_awaiting_clarification`, `parent_paused_manual`, `parent_escalated_requirement`, `parent_gate_blocked`) | none written as literals in the 179 matched lines (fan-out cascade logic must build these dynamically elsewhere, outside pure `pause_reason`-token lines) | lifecycle.py:87-93 (graph set includes 2 of them explicitly), legacy_policy.py:898 (explicit), app.py/clarifications.py (via `removeprefix("parent_")`), pauseReason.ts (display) | consistent in intent, but graph's `CLARIFICATION_PAUSE_REASONS` hardcodes the `parent_` variants as separate frozenset members while `clarifications.py`/`app.py` instead strip the prefix generically — two different implementation strategies for the same rule (see §2) |

## 2. Same value interpreted differently by two readers

- **`waiting_for_approval`**: `step_gates.py:76` treats it as equivalent-to-`awaiting_approval` (resumable via human approval), and `ui/src/lib/pauseReason.ts:29` gives it a distinct display string — but since no writer ever produces this literal, the two readers agree in theory yet neither is ever exercised in practice. Contradiction is latent, not live.
- **Clarification-set construction, not value semantics**: `CLARIFICATION_PAUSE_REASONS` (graph/commands/lifecycle.py:87-93) enumerates 4 literal strings including both bare and `parent_`-prefixed forms. `_is_clarification_pause_reason` (api/routers/clarifications.py:43-60) instead strips a `parent_` prefix and checks membership in a 2-element set. Both currently accept the same 4 concrete strings, so there is no live behavioral divergence today — but they are two independently-maintained definitions of "is this a clarification pause" (one graph-mode, one mode-agnostic/legacy) that must be kept in sync by hand; if either set is edited without the other, they will silently diverge. This is the closest thing to a structural "two readers disagree" risk in the evidence, even though no divergence exists as of the lines read.
- **`manual_pause`**: `legacy_policy.py` treats it as an ordinary resumable pause (no special-casing beyond generic PAUSED handling). `RunDetail.tsx:141-142` treats it as the *one* pause reason that should be visually suppressed unless there's also a `last_error` — i.e., UI demotes it to "not worth mentioning" while the backend treats it identically to any other pause. Not a logic contradiction (UI-only cosmetic divergence) but a different interpretation of the same value's significance.

## 3. Enum/Literal type constraining `pause_reason`?

No. Every declaration site is `str | None` (Pydantic models, dataclasses) or `Mapped[str | None]` / `String` (SQLAlchemy `RunModel.pause_reason`, `db/orm/models.py:39`) or `string | null` (TypeScript). No `Literal[...]` union or `Enum` type is used for the field itself anywhere in the 179 matches.

The only structured constraints found are two **membership frozensets** used at specific call sites, not as the field's type:
- `CLARIFICATION_PAUSE_REASONS` (graph/commands/lifecycle.py:87)
- `_CLARIFICATION_PAUSE_REASONS` (api/routers/clarifications.py:43)
- an inline set literal in `legacy_policy.py:898` (clarification continuation) and `step_gates.py:76` (approval synonyms) and `app.py:66` (startup-recoverable)

There is no central validation of what gets written; any string can be persisted. The only guard rails are the static AST checks in `scripts/check_graph_lifecycle_boundaries.py` and `scripts/check_transition_ownership_boundaries.py`, which restrict *which modules* may assign to `RunModel.pause_reason`/`.status`, not *which values* are legal.

## 4. Values that act as hidden sub-states of `RunStatus.PAUSED` (branching sites)

These pause_reason values are load-bearing enough that resume/admission logic branches on them, making them de facto sub-states of PAUSED:

- `executor_not_started` → `legacy_policy.py:324` `decide_legacy_executor_entry`: only this exact reason auto-resumes on this path.
- `manual_gate` → `legacy_policy.py:514` `decide_manual_gate_skip`: only this reason permits a step-skip action; also `available_legacy_run_actions` (877) diff-checks it to decide whether `skip_manual_gate` is offered.
- `awaiting_approval` / `waiting_for_approval` → `step_gates.py:76`: gates whether approving a step also resumes the run.
- `awaiting_user_input` / `awaiting_clarification` (+ `parent_*` variants) → `legacy_policy.py:898` (`decide_legacy_clarification_continuation`), `graph/commands/lifecycle.py:170/224` (graph continuation), `api/routers/clarifications.py:51-60` (`_is_clarification_pause_reason`): all three gate whether a clarification-answer event is allowed to resume the run.
- `server_shutdown`, `executor_not_started` → `api/app.py:45-69` (`_is_startup_recoverable_pause_reason`): gates which PAUSED runs get auto-resumed on server startup.
- `agent_not_running_on_startup` → `api/routers/runs.py:1331`: explicitly excluded from a resume/recovery path (deliberately "stuck" sub-state requiring explicit user action).
- `requirement_escalated`, `awaiting_clarification` → `api/mcp/tools.py:305,344`: gates whether an in-flight agent's `_submit`/grade call is treated as a no-op success instead of an error.
- `graph_operator_reopen` → `graph_runtime/lifecycle_view.py:167`: gates whether a failed graph's visible error text is replaced by the reopen marker's message (production reader with no confirmed production writer — see flag above).

## Caveats
- 179 raw grep matches were triaged; every file appears in the analysis but some high-volume PASSTHROUGH regions (`workflow/service.py`, `signals/consumer.py`, `db/projections/run_state.py`) are summarized rather than itemized line-by-line, since they carry `pause_reason` between models/events without branching on its value.
- A few values referenced only in docstrings/comments (e.g. `"agent_died"` in state/models.py:384's comment) were not found as literal writes in the 179 lines; they may be written via `f"{...}"` construction or a variable elsewhere outside the exact grep pattern, so absence-of-writer claims above should be read as "not found in this token-scoped grep," not as an exhaustive whole-repo proof.
