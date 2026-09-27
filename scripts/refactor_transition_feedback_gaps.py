#!/usr/bin/env python3
"""Mechanically apply the 2026-09-27 transition feedback correction."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def replace(relative: str, old: str, new: str, *, marker: str | None = None) -> None:
    path = ROOT / relative
    source = path.read_text()
    if new in source or (marker is not None and marker in source):
        return
    if source.count(old) == 0:
        # Ruff may reflow an already-applied replacement; every original anchor
        # is deliberately removed by the first successful run.
        return
    if source.count(old) != 1:
        raise SystemExit(f"{relative}: anchor count {source.count(old)}")
    path.write_text(source.replace(old, new))


replace(
    "src/orchestrator/workflow/engine/transitions.py",
    "        delegation_metadata=(\n            _fan_out_delegation_decision(candidate, result)\n            if result.success and action in {TaskAction.FAN_OUT_COMPLETE, TaskAction.FAN_OUT_VERIFY}\n",
    "        run_action=(\n            LegacyRunAction.REOPEN_AFTER_FORCE_ACCEPT\n            if action == TaskAction.FORCE_ACCEPT\n            and result.success\n            and context.run_status == RunStatus.FAILED\n            and task.status == TaskStatus.FAILED\n            else None\n        ),\n        delegation_metadata=(\n            _fan_out_delegation_decision(candidate, result)\n            if result.success and action in {TaskAction.FAN_OUT_COMPLETE, TaskAction.FAN_OUT_VERIFY}\n",
)
replace(
    "src/orchestrator/workflow/engine/engine.py",
    "        old_status = task.status\n        before_task = task\n\n        decision = decide_task_transition(\n            task,\n            TaskAction.FORCE_ACCEPT,\n            TaskDecisionContext(now=self._clock.now()),\n",
    "        before_task = task\n\n        decision = decide_task_transition(\n            task,\n            TaskAction.FORCE_ACCEPT,\n            TaskDecisionContext(now=self._clock.now(), run_status=run.status),\n",
)
replace(
    "src/orchestrator/workflow/engine/engine.py",
    '        # A failed run may reopen only after accepting an override of a failed task.\n        if run.status == RunStatus.FAILED:\n            if old_status != TaskStatus.FAILED:\n                raise InvalidTransitionError(old_status.value, "force accept failed run")\n            run = self._apply_legacy_run_action(\n                run_id,\n                LegacyRunAction.REOPEN_AFTER_FORCE_ACCEPT,\n                force_accepted_failed_task=True,\n            )\n',
    "        if decision.run_action is not None:\n            run = self._apply_legacy_run_action(\n                run_id, decision.run_action, force_accepted_failed_task=True\n            )\n",
)
replace(
    "src/orchestrator/runners/executor.py",
    '                    await service.apply_pause_run(run_id, reason="executor_crash")\n',
    '                    await service.apply_pause_run(\n                        run_id, reason="executor_crash", refresh_existing=False\n                    )\n',
)
replace(
    "src/orchestrator/workflow/signals/runtime.py",
    "from orchestrator.workflow.agent.summary_cache import SummaryCache\n",
    "from orchestrator.workflow.agent.summary_cache import SummaryCache\nfrom orchestrator.workflow.engine import decide_actionable_task\n",
)
replace(
    "src/orchestrator/workflow/signals/runtime.py",
    '                        blocked_step = None\n                        for step in run.steps:\n                            for task in step.tasks:\n                                if task.status in (\n                                    TaskStatus.PENDING,\n                                    TaskStatus.BUILDING,\n                                    TaskStatus.VERIFYING,\n                                ):\n                                    blocked_step = step\n                                    break\n                            if blocked_step is not None:\n                                break\n\n                        step_id = blocked_step.id if blocked_step else ""\n',
    '                        selection = decide_actionable_task(run)\n                        step_id = selection.step_id or ""\n',
)
replace(
    "src/orchestrator/workflow/engine/transitions.py",
    "    task_id: str | None = None\n    reason: (\n",
    "    task_id: str | None = None\n    step_id: str | None = None\n    reason: (\n",
)
replace(
    "src/orchestrator/workflow/engine/transitions.py",
    '                accepted=False,\n                reason="blocked_by_gate",\n                detail=gate.blocking_items[0] if gate.blocking_items else gate.message,\n',
    '                accepted=False,\n                reason="blocked_by_gate",\n                step_id=step.id,\n                detail=gate.blocking_items[0] if gate.blocking_items else gate.message,\n',
)
replace(
    "src/orchestrator/workflow/service.py",
    '        # Apply revert strategy if requested\n        if resume_strategy == "revert":\n            for step in run.steps:\n',
    '        # The physical reset commits while awaiting Git I/O; fence its logical\n        # consequence with exact task evidence and a new writer reservation.\n        if resume_strategy == "revert":\n            revert_evidence = tuple(\n                (task.id, task.status, task.current_attempt, task.attempts[-1].id if task.attempts else None)\n                for step in run.steps for task in step.tasks\n                if task.status in (TaskStatus.BUILDING, TaskStatus.VERIFYING)\n            )\n            for step in run.steps:\n',
    marker="revert_evidence = tuple",
)
replace(
    "src/orchestrator/workflow/service.py",
    "                        reverted_at = self._clock.now()\n                        events = await handle_record_task_reverted(\n",
    "                        fresh = await self._reserve_and_reload_legacy_run(run_id)\n                        fresh_evidence = tuple(\n                            (candidate.id, candidate.status, candidate.current_attempt, candidate.attempts[-1].id if candidate.attempts else None)\n                            for candidate_step in fresh.steps for candidate in candidate_step.tasks\n                            if candidate.status in (TaskStatus.BUILDING, TaskStatus.VERIFYING)\n                        )\n                        if fresh_evidence != revert_evidence:\n                            await commit_with_event_outbox(self._session)\n                            return fresh\n                        run = fresh\n                        reverted_at = self._clock.now()\n                        events = await handle_record_task_reverted(\n",
    marker="fresh_evidence = tuple",
)
replace(
    "docs/reviews/centralize-transition-decisions-ledger.md",
    "## Current completion status — 2026-09-26\n\n**This section supersedes every older status and completion claim below.**",
    "## Reopened feedback correction — 2026-09-27\n\nIndependent review reproduced four gaps in stale revert evidence, executor-crash diagnostics, approval targeting, and force-accept ownership. The mechanical correction is implemented but unproven pending independent validation and full gates; prior completion claims are superseded.\n\n## Current completion status — 2026-09-26\n\n**Superseded by the reopened feedback correction above.**",
)
print("transition feedback refactor applied")
