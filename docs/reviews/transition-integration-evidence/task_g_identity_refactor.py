"""One-shot Task G mechanical refactor for exact lifecycle identity threading.

Run from the repository root with:
    uv run python docs/reviews/transition-integration-evidence/task_g_identity_refactor.py

The script performs only deterministic signature/model/payload/call-site edits.
Semantic continuation policy and SQL evidence queries are intentionally edited
separately. It is idempotent: every replacement accepts either the old or new
form and fails if neither is present.
"""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]


def replace(path: str, old: str, new: str) -> None:
    target = ROOT / path
    text = target.read_text()
    if new in text:
        return
    if old not in text:
        raise RuntimeError(f"expected text missing from {path}: {old[:80]!r}")
    target.write_text(text.replace(old, new))


replace(
    "src/orchestrator/graph/command_models.py",
    "class PauseCommand(TriggerCommand):\n    error_detail: str | None = None\n",
    "class PauseCommand(TriggerCommand):\n    error_detail: str | None = None\n    lifecycle_obligation_id: str | None = None\n",
)
replace(
    "src/orchestrator/graph/models.py",
    "class RunLifecycleChangedPayload(StrictEventPayload):\n"
    "    command_type: str\n"
    "    from_state: str\n"
    "    to_state: str\n"
    "    trigger: str\n"
    "    node_id: str | None = None\n"
    "    patch_id: str | None = None\n"
    "    recovery_of_node_id: str | None = None\n"
    "    recovery_of_record_id: str | None = None\n"
    "    recovery_reason: str | None = None\n"
    "    reason: str | None = None\n"
    "    error_detail: str | None = None\n",
    "class RunLifecycleChangedPayload(StrictEventPayload):\n"
    "    command_type: str\n"
    "    from_state: str\n"
    "    to_state: str\n"
    "    trigger: str\n"
    "    node_id: str | None = None\n"
    "    patch_id: str | None = None\n"
    "    recovery_of_node_id: str | None = None\n"
    "    recovery_of_record_id: str | None = None\n"
    "    recovery_reason: str | None = None\n"
    "    reason: str | None = None\n"
    "    error_detail: str | None = None\n"
    "    lifecycle_obligation_id: str | None = None\n"
    "    continuation_request_id: str | None = None\n"
    "    continuation_pause_obligation_id: str | None = None\n",
)
replace(
    "src/orchestrator/graph/command_models.py",
    "class ResumeCommand(TriggerCommand):\n    pass\n",
    "class ResumeCommand(TriggerCommand):\n    continuation_request_id: str | None = None\n    continuation_pause_obligation_id: str | None = None\n",
)
replace(
    "src/orchestrator/graph/commands/lifecycle.py",
    "    pause_position: int | None = None\n\n\nclass GraphContinuationFacts",
    "    pause_position: int | None = None\n    pause_obligation_id: str | None = None\n\n\nclass GraphContinuationFacts",
)
replace(
    "src/orchestrator/graph/commands/lifecycle.py",
    "    pause_position: int | None = None\n    pause_clarification_request_id: str | None = None\n",
    "    pause_position: int | None = None\n    pause_obligation_id: str | None = None\n    pause_edge_position: int | None = None\n    pause_receipt_position: int | None = None\n    pause_clarification_request_id: str | None = None\n    accepted_resume_position: int | None = None\n    resume_edge_position: int | None = None\n    resume_receipt_position: int | None = None\n",
)
replace(
    "src/orchestrator/workflow/graph_driver.py",
    "    error_detail: str | None = None,\n    journal_max_bytes:",
    "    error_detail: str | None = None,\n    lifecycle_obligation_id: str | None = None,\n    journal_max_bytes:",
)
replace(
    "src/orchestrator/workflow/graph_driver.py",
    '{"trigger": reason, "error_detail": error_detail},',
    '{\n                    "trigger": reason,\n                    "error_detail": error_detail,\n                    "lifecycle_obligation_id": lifecycle_obligation_id,\n                },',
)
replace(
    "src/orchestrator/workflow/signals/consumer.py",
    "                    error_detail=error_detail,\n                    journal_max_bytes=",
    '                    error_detail=error_detail,\n                    lifecycle_obligation_id=(\n                        f"signal:{signal_position}" if signal_position is not None else None\n                    ),\n                    journal_max_bytes=',
)
replace(
    "src/orchestrator/workflow/service.py",
    '                    "clarification_pause_position": decision.expected_pause_position,\n'
    '                    "expected_pause_reason": decision.expected_pause_reason,',
    '                    "clarification_pause_position": decision.expected_pause_position,\n'
    '                    "clarification_pause_obligation_id": (decision.identity.pause_obligation_id),\n'
    '                    "expected_pause_reason": decision.expected_pause_reason,',
)
replace(
    "src/orchestrator/workflow/signals/consumer.py",
    '        service: WorkflowService,\n    ) -> None:\n        """PAUSE:',
    '        service: WorkflowService,\n        signal_position: int | None = None,\n    ) -> None:\n        """PAUSE:',
)
replace(
    "src/orchestrator/workflow/signals/consumer.py",
    "            await self._handle_pause(run_id, payload, session, service)",
    "            await self._handle_pause(\n                run_id, payload, session, service, signal_position=signal_position\n            )",
)

print("changed/verified:")
for item in (
    "src/orchestrator/graph/command_models.py",
    "src/orchestrator/graph/models.py",
    "src/orchestrator/graph/commands/lifecycle.py",
    "src/orchestrator/workflow/graph_driver.py",
    "src/orchestrator/workflow/signals/consumer.py",
    "src/orchestrator/workflow/service.py",
):
    print(item)
