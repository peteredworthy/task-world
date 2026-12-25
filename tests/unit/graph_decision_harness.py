"""Drive the reliable-plan feature routine through the pure kernel, one decision at a time.

`DecisionRun` extends `ProgramRun` with the decision-v1 envelope. A reply is the
`outputs` object a runner submits. The harness builds the request, worker records
and candidate inspection from it exactly as the runtime does.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
import functools
import hashlib
import json
from typing import Any, cast

from orchestrator.config import RoutineConfig, load_routine_from_path
from orchestrator.graph import (
    CandidateInspection,
    CheckResultRecord,
    DECISION_COMPILER_CONTRACT_VERSION,
    DecisionSubmissionEnvelope,
    EventEnvelope,
    FileStateRecord,
    RunnerBoundaryEntry,
    callback_payload_identity,
    candidate_inspection_digest,
    canonical_decision_answer,
    canonical_decision_answer_hash,
    compile_routine,
    decision_answer_schema_for_node,
    node_states_view,
    resolve_decision_applicability,
    resolve_decision_context,
)
from orchestrator.graph_runtime import GraphDispatchContext
from orchestrator.graph_runtime.dispatch import (
    _authoritative_final_acceptance_snapshot,
    _check_command_definition,
    _check_invocation,
    _check_timeout_seconds,
    _work_result_controller_records,
)
from orchestrator.graph_runtime.prompts import (
    _add_evaluated_record_citations,
    _candidate_id_for_check,
    _evaluated_record_citations,
)
from tests.unit.graph_program_harness import (
    CLEANUP_FIELDS,
    REFUSALS,
    ROUTINES,
    Agent,
    ProgramRun,
    Turn,
    _oid,
)

OUTPUT = "docs/graph-approach/decision-smoke-output.txt"
FIXTURE = ROUTINES.parent / "tests/fixtures/graph/reliable_plan_fff4f6b7.json"
INLINE_LIMIT = 4096


def decision_routine() -> RoutineConfig:
    source = load_routine_from_path(ROUTINES / "dynamic-graph-feature/routine.yaml").model_dump(
        mode="json", by_alias=True
    )
    source.update(agent_interaction_contract="decision-v1", semantic_artifact_schemas=[])
    return RoutineConfig.model_validate(source)


def batch(key: str, *, needs: tuple[str, ...] = (), checks: int = 1, **more: Any) -> dict[str, Any]:
    """One authored batch of the implementation plan."""
    return {
        "key": key,
        "objective": f"Implement the bounded {key} change.",
        "scope": [OUTPUT],
        "requirements": ["r1"],
        "acceptance": [f"The {key} candidate is present."],
        "checks": [
            {"name": f"{key} check {n}", "command_definition": {"argv": ["sh", "-c", f"true {n}"]}}
            for n in range(checks)
        ],
        **({"depends_on": list(needs)} if needs else {}),
        **more,
    }


def evidence_in(prompt: str, *, verifier: bool) -> dict[str, Any]:
    """The bound evidence of the decision packet in this prompt."""
    heading = "Verification decision packet:\n" if verifier else "Decision packet:\n"
    return json_after(prompt, heading)["bound_evidence"]


def json_after(prompt: str, heading: str) -> Any:
    assert heading in prompt, heading
    return json.JSONDecoder().raw_decode(prompt.split(heading, 1)[1])[0]


def evidence(turn: Turn) -> dict[str, Any]:
    return evidence_in(turn.prompt, verifier=turn.kind == "verifier")


def section(turn: Turn, heading: str) -> Any:
    return json_after(turn.prompt, heading)


def stage(turn: Turn) -> str:
    return str(turn.context.node_payload.get("semantic_stage"))


Judge = Callable[[dict[str, Any]], str | None]


def findings_for(packet: dict[str, Any], judge: Judge, *, cites: str) -> dict[str, Any]:
    """Grade every offered obligation. `judge` returns the reason one fails, or None."""
    return {
        "decision": {
            "findings": [
                {
                    "obligation": item["alias"],
                    "grade": "F" if (reason := judge(item)) else "A",
                    "reason": reason or "The exact evidence satisfies this obligation.",
                    "evidence": [
                        alias
                        for alias, record in packet["evidence_aliases"].items()
                        if record == cites
                    ],
                }
                for item in packet["obligations"]
            ]
        }
    }


def findings(turn: Turn, judge: Judge = lambda _obligation: None) -> dict[str, Any]:
    """Grade the one candidate this reviewer was offered."""
    packet = evidence(turn)
    return findings_for(packet, judge, cites=next(iter(packet["candidate_record_ids"]), ""))


def write_line(turn: Turn, line: str) -> dict[str, Any]:
    turn.files[OUTPUT] = turn.files.get(OUTPUT, b"") + line.encode() + b"\n"
    return {"decision": {"status": "ready", "summary": "Inspect the output."}}


def standard(
    batches: list[dict[str, Any]], **overrides: Callable[[Turn], Any]
) -> Callable[[Turn], Any]:
    """Answer each stage plainly. An override is named `<worker|verifier>_<batch key>` or a stage."""

    def agent(turn: Turn) -> Any:
        key = f"{turn.kind}_{turn.context.node_payload.get('declared_batch_id')}"
        if special := overrides.get(key) or overrides.get(stage(turn)):
            return special(turn)
        if stage(turn) == "initial_planning":
            return {
                "decision": {
                    "questions": ["Which bounded plan should be verified?"],
                    "rationale": "The runtime supplied the scope and requirement.",
                    "paths_to_inspect": ["docs/dynamic-smoke.md"],
                }
            }
        if stage(turn) == "discovery":
            return {"semantic_artifact": {"summary": "A bounded plan.", "batches": batches}}
        if stage(turn) == "successor_planning":
            return {
                "decision": {
                    "disposition": "proceed",
                    "implementation_notes": "Execute the bound batch.",
                }
            }
        if turn.kind == "worker":
            return write_line(turn, f"{turn.context.node_payload.get('declared_batch_id')} done")
        return findings(turn)

    return agent


class DecisionTurn(Turn):
    """A turn whose prompt is rendered once. Its context never changes."""

    @functools.cached_property
    def prompt(self) -> str:
        return super().prompt


@dataclass
class DecisionRun(ProgramRun):
    """A started decision-v1 feature run and everything accepted for it so far."""

    routine: RoutineConfig = field(default_factory=decision_routine)
    commands: dict[str, list[str]] = field(default_factory=dict)
    specification: str = "Produce the decision-smoke output."
    acceptance_command: str = f"test -s {OUTPUT}"

    @property
    def config(self) -> dict[str, Any]:
        """What the user chose for this run."""
        return {
            "feature_spec_path": "docs/dynamic-smoke.md",
            "feature_spec_content": self.specification,
            "acceptance_command": self.acceptance_command,
            "hidden_oracle_command": f"test -s {OUTPUT}",
            "patch_budget": 8,
            "gap_policy_profile": "standard",
        }

    def start(self) -> DecisionRun:
        self.trees["routine-snapshot"] = dict(self.seed_files)
        config = {
            **self.config,
            "reliable_plan_skeleton_id": "reliable-plan-fff4f6b7-v1",
            "reliable_plan_model_assignments": json.loads(FIXTURE.read_text())["luna_arm"],
            "reliable_plan_selected_runner_type": "codex_server",
            "reliable_plan_one_horizon_authorized": True,
            "reliable_plan_remaining_horizons": 2,
            **self.parameters,
        }
        self.command(
            "seed_compiled_events",
            {
                "events": compile_routine(
                    self.routine,
                    self.clock,
                    self.ids,
                    run_id=self.run_id,
                    task_units=True,
                    run_config=config,
                )
            },
        )
        self.command("accept_run", {})
        self.command("start", {})
        return self

    def fork(self) -> DecisionRun:
        return cast(DecisionRun, super().fork())

    def start_ready(self) -> dict[str, Turn]:
        started: dict[str, Turn] = {
            node: DecisionTurn(turn.context, turn.files, turn.base)
            for node, turn in super().start_ready().items()
        }
        self.turns[len(self.turns) - len(started) :] = started.values()
        return started

    def advance(self, agent: Agent, done: Callable[[DecisionRun], bool]) -> DecisionRun:
        """Play whole rounds until `done`, leaving no execution running."""
        while not done(self):
            started = self.start_ready()
            assert started, node_states_view(self.state)
            for turn in started.values():
                self.play(agent, turn)
        return self

    def submit(self, turn: Turn, reply: Any) -> list[EventEnvelope]:
        applicability = resolve_decision_applicability(self.state, turn.node)
        if turn.kind == "check" or applicability is None:
            return super().submit(turn, reply)
        # The answer belongs to the question as dispatched, not to the latest state.
        context = turn.context
        port = applicability.output_port
        answer = {
            **reply,
            port: canonical_decision_answer(cast(Any, applicability.family), reply[port]),
        }
        request_id = f"decision-request-{context.execution_id}"
        snapshot = f"{context.execution_id}-staged"
        records: list[dict[str, Any]] | None = None
        capture: dict[str, Any] | None = None
        if applicability.family == "work_result":
            if answer[port]["status"] == "ready":
                capture = self._file_state(context, turn, snapshot)
            staged = self._boundary(context, turn.files, "staged")
            records = _work_result_controller_records(
                context,
                answer=answer,
                decision_request_id=request_id,
                snapshot_id=staged["staged_snapshot_id"],
                snapshot_ref=staged["staged_snapshot_ref"],
                commit_sha=staged["staged_commit_sha"],
                tree_sha=staged["staged_tree_sha"],
                boundary_entries=[
                    RunnerBoundaryEntry.model_validate(entry)
                    for entry in staged["boundary_entries"]
                ],
                runtime_file_state=FileStateRecord.model_validate(capture) if capture else None,
            )
        resolved = resolve_decision_context(context.graph_projection, context.node_id)
        question = resolved.protected_question_context()
        question_hash, question_size = callback_payload_identity(question)
        schema_id, version, schema_sha256, _schema = decision_answer_schema_for_node(
            context.graph_projection, context.node_id
        )
        payload = DecisionSubmissionEnvelope.model_validate(
            {
                "format": "decision-submission-v1",
                "request": {
                    "decision_request_id": request_id,
                    "execution_id": context.execution_id,
                    "routine_snapshot_record_id": resolved.routine_snapshot_record_id,
                    "interaction_contract": "decision-v1",
                    "answer_schema_id": schema_id,
                    "answer_schema_version": version,
                    "answer_schema_sha256": schema_sha256,
                    "compiler_contract_version": DECISION_COMPILER_CONTRACT_VERSION,
                    "question_context_ref": artifact(question_hash, question_size),
                    "question_context_sha256": question_hash,
                    "bound_inputs": resolved.bound_inputs,
                },
                "answer_attempt_id": f"attempt-{context.execution_id}",
                "answer": answer,
                "answer_sha256": canonical_decision_answer_hash(answer),
                "runtime_file_state": capture,
            }
        ).model_dump(mode="json", by_alias=True)
        return self._settle(
            context,
            turn,
            snapshot,
            payload,
            question,
            {
                "observed_graph_position": context.graph_position,
                "idempotency_key": f"{request_id}:submit",
                "decision_answer_receipt_ref": artifact(*callback_payload_identity(answer)),
                "controller_output_records": records,
                "complete_node": True,
                "new_state": "failed" if answer[port].get("status") == "blocked" else "completed",
            },
        )

    def play(self, agent: Agent, turn: Turn) -> list[EventEnvelope]:
        if turn.kind == "final_gate":
            return self._must(
                "evaluate_final_gate",
                {
                    "node_id": turn.node,
                    "lease_id": turn.context.lease_id,
                    "lease_generation": turn.context.lease_generation,
                },
            )
        if turn.kind != "check":
            return super().play(agent, turn)
        reply = self.check(stage(turn), [stage(turn)], turn.files)
        events = self.submit(turn, reply)
        assert not any(e.event_type in REFUSALS for e in events), events
        return events

    def _settle(
        self,
        context: GraphDispatchContext,
        turn: Turn,
        snapshot: str,
        payload: dict[str, Any],
        question: dict[str, Any],
        extra: dict[str, Any],
    ) -> list[EventEnvelope]:
        """Stage, witness and finalize one answer, then apply its snapshot cleanup."""
        digest, size = callback_payload_identity(payload)
        boundary = self._boundary(context, turn.files, "staged")
        staged = self.command(
            "stage_runner_submission",
            {
                **self._callback(context),
                **boundary,
                **extra,
                "payload": payload,
                "payload_hash": digest,
                "payload_ref": artifact(digest, size),
            },
        )
        if any(event.event_type in REFUSALS for event in staged):
            return staged
        self.trees[_oid(snapshot)] = dict(turn.files)
        close = next(e for e in staged if e.event_type == "runner_close_requested")
        final = self._boundary(context, turn.files, "final")
        self._must(
            "witness_runner_completion",
            {
                **final,
                **{key: value for key, value in boundary.items() if key.startswith("staged_")},
                "staged_payload_hash": digest,
                "staged_payload_size_bytes": size,
                "staged_boundary_hash": final["boundary_hash"],
                "runner_return_kind": "terminal_answer_completed",
                "close_request_id": close.payload["close_request_id"],
            },
        )
        finalized = self.command(
            "finalize_runner_execution",
            {
                **final,
                "callback_payload": payload,
                "decision_base_graph_position": context.graph_position,
                "decision_question_context": question,
                "controller_output_records": extra["controller_output_records"],
            },
        )
        for event in finalized:
            if event.event_type == "cleanup_requested":
                self._must(
                    "record_managed_snapshot_cleanup_applied",
                    {
                        **{key: event.payload[key] for key in CLEANUP_FIELDS},
                        "deleted_snapshot_ref": True,
                    },
                )
        return [*staged, *finalized]

    def _file_state(
        self, context: GraphDispatchContext, turn: Turn, snapshot: str
    ) -> dict[str, Any]:
        record = super()._file_state(context, turn, snapshot)
        entries = {
            entry["path"]: entry
            for entry in self._boundary(context, turn.files, "staged")["boundary_entries"]
        }
        paths = [item["path"] for item in record["paths"]]
        git = record["git"]
        inspection = CandidateInspection.model_validate(
            {
                "coverage": "classified_staged_source_paths_only",
                "file_state_record_id": record["record_id"],
                "snapshot_id": record["snapshot_id"],
                "commit_sha": git["commit_sha"],
                "tree_sha": git["tree_sha"],
                "snapshot_ref": git["ref"],
                "eligible_path_count": len(paths),
                "excluded_path_count": 0,
                "omitted_path_count": 0,
                "entries": [_inspected(path, turn.files[path]) for path in paths],
                "staged_source_paths": [
                    {"boundary": entries[path], "classification": "unknown_untracked"}
                    for path in paths
                ],
            }
        ).model_dump(mode="json")
        git["diff_summary"] = {
            "candidate_inspection": inspection,
            "candidate_inspection_sha256": candidate_inspection_digest(inspection),
        }
        return record

    def _command_record(self, turn: Turn, reply: tuple[int, str]) -> dict[str, Any]:
        context = self._refresh(turn.context)
        node = context.node_payload
        definition = _check_command_definition(node, context.graph_events, context.graph_projection)
        _invocation, command_text, shell = _check_invocation(definition)
        exit_code, stdout = reply
        status = "passed" if exit_code == 0 else "failed"
        candidate = (
            _authoritative_final_acceptance_snapshot(context)[1].candidate_id
            if stage(turn) == "final_acceptance"
            else _candidate_id_for_check(context)
        )
        record = {
            "record_id": f"check-{context.execution_id}",
            "record_kind": "output",
            "record_type": "check_result",
            "producer_node_id": context.node_id,
            "port": "check_result",
            "schema": "CheckResult",
            "candidate_id": candidate,
            "task_region_id": node.get("task_region_id") or context.node_id,
            "attempt_number": int(node.get("attempt_number", 0)),
            "value": {
                "status": status,
                "classification": status,
                "command_id": str(definition.get("id") or context.node_id),
                "command_binding": definition.get("command_binding") or node.get("command_binding"),
                "command_text": command_text,
                "command": definition,
                "worktree_path": "/checkout",
                "source_worktree_path": "/checkout",
                "execution_worktree_path": "/checkout",
                "base_snapshot_id": context.base_snapshot_id,
                "execution_snapshot_id": context.base_snapshot_id,
                "execution_snapshot_ref": f"refs/orchestrator/snapshots/{context.base_snapshot_id}",
                "execution_id": context.execution_id,
                "exit_code": exit_code,
                "duration_ms": 1,
                "stdout_tail": stdout,
                "stderr_tail": "",
                "stdout_truncated": False,
                "stderr_truncated": False,
                "timeout_seconds": _check_timeout_seconds(definition),
                "environment_policy": {
                    "cwd": "/checkout",
                    "env": "inherited",
                    "shell": shell,
                    "source_worktree_path": "/checkout",
                    "snapshot_id": context.base_snapshot_id,
                    "dependency_provisioning": [],
                },
                "source": definition.get("source") or "node_command_definition",
            },
        }
        cited = _add_evaluated_record_citations(
            record, _evaluated_record_citations(context), value=True
        )
        return CheckResultRecord.model_validate(cited).model_dump(mode="json")


def artifact(content_hash: str, size: int) -> dict[str, Any]:
    """The reference the content-addressed store would return for these bytes."""
    return {
        "artifact_id": content_hash,
        "content_hash": content_hash,
        "size_bytes": size,
        "media_type": "application/json",
        "encoding": "utf-8",
        "storage_uri": f"artifact://sha256/{content_hash.removeprefix('sha256:')}",
    }


def _inspected(path: str, content: bytes) -> dict[str, Any]:
    blob = hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()
    entry = {
        "path": path,
        "file_type": "file",
        "mode": "100644",
        "blob_oid": blob,
        "size_bytes": len(content),
    }
    if len(content) > INLINE_LIMIT:
        return {**entry, "omitted_bytes": len(content), "unavailable_reason": "content_byte_limit"}
    return {
        **entry,
        "bytes_base64": base64.b64encode(content).decode(),
        "utf8_valid": True,
        "utf8_text": content.decode(),
        "content_complete": True,
    }
