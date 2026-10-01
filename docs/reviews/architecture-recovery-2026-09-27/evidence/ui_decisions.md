# UI status-semantics audit

## 1. Raw site inventory (non-test files)

`grep -rnE "=== *'(active|paused|stopping|completed|failed|cancelled|draft|pending|building|pending_user_action|verifying|recovering|fan_out_running|graph|legacy)'" ui/src` (excluding *.test.*): **86 sites**. Same pattern in `*.test.*` files: **0** (test files don't compare literals this way; they use fixtures/mocks instead, so no separate count needed there).

Key sites, file:line — decision — literal set:

- `ui/src/components/ConnectionIndicator.tsx:17` — show reconnect button on ws status — `'failed'`
- `ui/src/components/GraphPanel.tsx:23,26` — pick chip color for graph run state — `'failed'`, `'completed'`
- `ui/src/components/GraphPanel.tsx:319` — find the currently active node lease — `'active'`
- `ui/src/components/dashboard/RunCard.tsx:24-26` (`canAct`) — button availability — reads backend `run.available_actions?.includes(action)` (NOT a literal recompute; delegates to backend)
- `ui/src/components/dashboard/RunCard.tsx:28-32` (`resumeLabel`) — choose "Retry finalization"/"Reopen run"/"Resume" label — `'finalizing'`, `'finalization_failed'`, `'failed'`
- `ui/src/components/dashboard/RunCard.tsx:36-100` (`StatusIcon`) — pick icon/animation per run status — `'completed'`,`'active'`,`'finalizing'`,`'stopping'`,`'paused'`,`'failed'`,`'cancelled'`,`'finalization_failed'`,`'blocked'`
- `ui/src/components/dashboard/RunCard.tsx:159,261` — decide whether to show a "hide resume affordance" fallback UI — `'failed'`,`'cancelled'`,`'completed'` combined with `!canAct(run,'resume')`
- `ui/src/components/dashboard/RunCard.tsx:402-530` — pick clarification/approval task id depending on graph vs legacy — `execution_mode === 'graph'`, `approval_status === 'pending'`
- `ui/src/components/dashboard/RunCard.tsx:674,683` — active-run pulse-glow border — `run.status === 'active'`
- `ui/src/components/dashboard/RunDetail.tsx:283` — decide whether to surface "agent error" panel — `'paused'`,`'failed'`
- `ui/src/components/dashboard/RunDetail.tsx:318` — show pause-reason detail block — `'paused'`
- `ui/src/components/dashboard/RunDetail.tsx:349-351` — Resume vs Reopen button label/aria — `'failed'`
- `ui/src/components/dashboard/RunDetail.tsx:378` — show Back-Merge button — `execution_mode !== 'graph'`, `status === 'paused'`
- `ui/src/components/dashboard/RunDetail.tsx:405` — show "Merged" badge — `'completed'`
- `ui/src/components/dashboard/RunDetail.tsx:637` — show legacy RecoveryPanel — `'failed'`, `execution_mode !== 'graph'`
- `ui/src/components/dashboard/RunDetail.tsx:665` — show escalation banner — `'paused'` + `pause_reason === 'requirement_escalated'`
- `ui/src/components/dashboard/StepTimeline.tsx:80` / `ui/src/lib/stepTimelineUtils.ts:7` — count completed/failed tasks in a step for progress bar — `'completed'`,`'failed'`
- `ui/src/components/detail/sharedUtils.ts:40,51-73` (`IN_PROGRESS_TASK_STATUSES`, `getLatestAttemptContext`) — is this attempt still in-flight / should failure card show — `{'building','verifying','fan_out_running'}`, `'failed'`, `'recovering'`
- `ui/src/components/detail/RecoveryPanel.tsx:21-23` — badge color for legacy recovery status — `'completed'`,`'failed'`,`'building'`,`'verifying'`
- `ui/src/components/detail/InspectorPanel.tsx:354,390,414-415,495,571` — retry button enablement, "is promptable", which live prompt to show — `'failed'`,`'paused'`,`'building'`,`'verifying'`,`'recovering'`
- `ui/src/components/dashboard/RunBoard.tsx:171-307` — task chip color, "hasFailed" step rollup, step-completed count — `'completed'`,`'building'`,`'verifying'`,`'recovering'`,`'failed'`
- `ui/src/components/detail/TaskDetailCard.tsx:78-609` — spinner vs check vs X icon selection, "isPromptable" — `{'building','verifying','recovering','fan_out_running'}`,`'completed'`,`'failed'`
- `ui/src/components/detail/ActivityFeed.tsx:99-306` — per-event icon, step "isBlocked"/"doneTasks" rollups — `'building'`,`'verifying'`,`'fan_out_running'`,`'completed'`,`'failed'`
- `ui/src/components/detail/FanOutContent.tsx:8-9` — fan-out child completed/failed counts — `'completed'`,`'failed'`
- `ui/src/components/review/TestPanel.tsx:32,61` — show failure styling for a test run — `'failed'`,`'error'`
- `ui/src/components/run/ResumeDialog.tsx:149-152` — "Reopen Run" vs "Resume Run" title/copy — `'failed'`
- `ui/src/lib/outcome.ts:11` — label for attempt outcome — `'failed'`
- `ui/src/components/run/resumeOptions.ts:6` (`canResetWorktreeOnResume`) — whether to offer "reset worktree" checkbox — `execution_mode === 'legacy'`
- `ui/src/pages/Dashboard.tsx:113,146` — badge for pending approval gate; count of active runs for header stat — `approval_status === 'pending'`, `status === 'active'`
- `ui/src/hooks/useApi.ts:24,41,54,462` (`TERMINAL_STATUSES`) — polling cadence (slow-poll when all runs terminal) and whether to keep refetching a single run — `{'completed','failed','cancelled','stopping'}` in the Set, but the inline check at line 54 (`useRun`'s `refetchInterval`) uses only `{'completed','failed','cancelled'}` — **'stopping' is inconsistently included/excluded between the two "is this run done polling" checks in the same file**
- `ui/src/lib/runStuck.ts:7` (`isRunStuck`) — detect a stuck run (failed task at max attempts) to show a warning banner — `status !== 'active'` guard, `task.status === 'failed'`

Additional non-`===` literal-based sets found:
- `ui/src/hooks/useApi.ts:24` `TERMINAL_STATUSES = new Set(['completed','failed','cancelled','stopping'])`
- `ui/src/components/detail/sharedUtils.ts:40` `IN_PROGRESS_TASK_STATUSES = new Set<TaskStatus>(['building','verifying','fan_out_running'])`
- `ui/src/lib/status.ts` — `runStatusColor`/`taskStatusColor`/`checklistStatusColor`/`priorityColor` — exhaustive switch statements over every status literal, purely for CSS class selection (color, not action/lifecycle semantics, but still a full recompute of "what does each status mean visually")

## 2. Grouped conceptual decisions

| Decision | #sites | Literal sets agree? | Backend already exposes it? | UI ignores backend? |
|---|---|---|---|---|
| **Which run actions are currently valid** (pause/resume/cancel/start availability) | RunCard.tsx `canAct` (1 clean site) + RunDetail.tsx action buttons (5 sites) | N/A — RunCard defers fully to `available_actions`; RunDetail also reads `available_actions` but then re-guards with its own status literals (`!['finalizing','finalization_failed'].includes(status)`, `execution_mode !== 'graph'`) | Yes — `RunResponse.available_actions` + `action_availability` (with `available`, `required_inputs`) computed server-side in `src/orchestrator/api/routers/runs.py:550-586` from `available_legacy_run_actions`/graph lifecycle | **Partially** — RunDetail.tsx layers extra hand-coded status checks (lines 349-351 label, 378 back-merge, 637 recovery panel) on top of the backend-provided list instead of trusting it alone |
| **Run finished / stop polling / terminal-ness** | `useApi.ts` TERMINAL_STATUSES set + separate inline check in `useRun`; `RunCard.tsx` "hide resume UI" checks; `RunDetail.tsx` agentError guard | **No** — two different literal sets for "is this run done" in the same file (`useApi.ts` line 24 includes `'stopping'`, line 54 doesn't) | No — backend has no `is_terminal` field on `RunResponse`; UI derives terminality itself everywhere | Recomputed from scratch, no backend field to ignore, but internally inconsistent |
| **Task in-progress / active vs settled** | `sharedUtils.ts` IN_PROGRESS_TASK_STATUSES; `RunBoard.tsx`, `TaskDetailCard.tsx`, `ActivityFeed.tsx`, `InspectorPanel.tsx` each re-list `{'building','verifying','recovering'/'fan_out_running'}` combos | **Mostly, but not exactly** — `sharedUtils.ts` omits `'recovering'` from its in-progress set while `TaskDetailCard.tsx`/`ActivityFeed.tsx` include it in their spinner-icon set; `InspectorPanel.tsx`'s "isPromptable" set is only `{'building','verifying'}` (excludes `fan_out_running`/`recovering`) | No — backend `TaskResponse.task_status`/`status` is a plain string; no `is_active`/`is_terminal`/`display_status` field | Recomputed independently in ≥5 files with slightly different literal sets each time |
| **Task/step "done" rollups** (progress bars, fan-out counts) | StepTimeline.tsx, stepTimelineUtils.ts, RunBoard.tsx, ActivityFeed.tsx, FanOutContent.tsx | Yes — all use `status === 'completed' || status === 'failed'` as "done" | No | Recomputed per-component, duplicated ~5x |
| **Active vs upcoming task classification** (dashboard task list grouping) | `activity.ts` `classifyTasks` (1 site, canonical) | N/A (single source) | No — backend doesn't expose "has activity" per task | See §4 |
| **Reopen vs Resume wording / worktree reset option** | RunCard.tsx, RunDetail.tsx, ResumeDialog.tsx, resumeOptions.ts | Yes, all key off `status === 'failed'` for "reopen" wording, and `execution_mode === 'legacy'` for worktree-reset | No — backend doesn't send a display label or a `supports_worktree_reset` flag | Recomputed in 3 separate components with matching logic (no divergence, but triplicated) |
| **Status → color/label for badges/icons** | `status.ts` (4 exhaustive switches), `RunCard.tsx StatusIcon`, `GraphPanel.tsx runStateChipClass`, `RecoveryPanel.tsx`, `RunBoard.tsx` chip colors, `ActivityFeed.tsx` icon picks, `TaskDetailCard.tsx` icon picks | No — `status.ts`'s `runStatusColor` treats `'stopping'` as "paused" styling while `RunCard.tsx StatusIcon` gives `'stopping'` its own distinct pulsing dot; `GraphPanel.tsx`'s `runStateChipClass` only distinguishes failed/completed/other (3-way), far coarser than `status.ts`'s 10-way switch | No — purely a UI presentation concern; there is no `display_status` backend field, so this category is not really "ignoring" the backend, just an area with no backend-provided decision | N/A (backend doesn't offer this) |
| **`execution_mode` graph vs legacy branching** | RunCard.tsx (3 sites), RunDetail.tsx (2 sites), resumeOptions.ts (1 site) | Yes, all compare to `'graph'`/`'legacy'` directly | Backend exposes `execution_mode` itself (which is fine, it's data) but does NOT expose a "which UI features apply" decision (e.g. no `supports_back_merge`/`supports_worktree_reset` flag) — UI infers feature availability from the raw mode string | UI recomputes "does this feature apply" from the mode literal instead of a capability flag |

## 3. Generated enum file

Yes: `ui/src/types/generated-enums.ts`, generated by `scripts/export_enums.py` from `src/orchestrator/config/enums.py` (str Enums: `RunStatus`, `TaskStatus`, `ChecklistStatus`, `Priority`, `AgentRunnerType`, `RoutineSource`, `GateType`, `MergeStrategy`, `StepType`, `Complexity`, `ModelProfile`). Re-exported via `ui/src/types/enums.ts` (`export type * from './generated-enums'`).

- **Uses the generated types** (for type annotations only, e.g. `TaskStatus`, `RunStatus` as parameter/field types): `sharedUtils.ts`, `status.ts`, `StatusBadge.tsx`, `runStuck.ts` (via `RunResponse` import), most components importing `RunResponse`/`TaskStatus` from `../types`.
- **Hard-codes the literal values anyway** instead of deriving from the enum (e.g. no `RunStatus.Failed`, just the string `'failed'`) — **all 86 comparison sites listed in §1** use raw string literals rather than referencing enum members. TypeScript's structural typing makes this "safe" at compile time (the literal must be a member of the union) but there is no single source of truth used at the *value* level — e.g. `TERMINAL_STATUSES`, `IN_PROGRESS_TASK_STATUSES`, and every switch in `status.ts` re-type the literal strings by hand rather than iterating/deriving from `RunStatus`/`TaskStatus`. Additionally, several UI-only statuses that do NOT exist in the generated enums are mixed in ad hoc: `'finalizing'`, `'finalization_failed'`, `'blocked'`, `'stopping'` (this one is in the enum), `'error'` (TestPanel) — these are synthesized UI/graph-lifecycle states not present in `RunStatus`'s Python source, further evidence the UI is inventing its own status vocabulary beyond the shared enum.

## 4. `classifyTasks` (ui/src/lib/activity.ts:88-136)

Inputs combined:
- `events: ActivityEvent[]` — scans for `event_type === 'task_status_changed'` to build a `Set` of task IDs that have "activity"
- `run.steps[].tasks[].status` — the task's current status field

Decision: a task is "active" (has been worked on) if `activeTaskIds.has(task.id) || task.status !== 'pending'`; otherwise it's "upcoming". This is a manual reconstruction of "has this task started" that the backend does not directly expose (no `has_started`/`display_status` field on `TaskSummary`) — it's inferred from combining the event stream with the status enum.

No other module reimplements this exact combined (events + status) classification, but the general "started vs not" concept is echoed in narrower single-signal forms elsewhere: `IN_PROGRESS_TASK_STATUSES` (sharedUtils.ts) and the "isPromptable" checks (InspectorPanel.tsx, TaskDetailCard.tsx) both independently decide "is this task currently doing work" using only `task.status`, without consulting events — a lighter-weight, status-only variant of the same underlying question `classifyTasks` answers with two signals.
