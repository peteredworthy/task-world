"""Drive a typed program through the pure graph kernel, one node at a time.

`ProgramRun` plays the runtime's part in memory. It grants leases, assembles the
dispatch context the runtime would, turns a scripted reply into the records the
runtime submits, and sends the runtime's commands in their production order.
A checkout is a dict of path to bytes. There is no database, Git or process.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

from orchestrator.config import ProgramCommand, RoutineConfig, program_digest
from orchestrator.graph import (
    CheckResultRecord,
    EventEnvelope,
    FakeClock,
    GraphCommandContext,
    GraphProjection,
    SequentialIdGenerator,
    apply_command,
    boundary_manifest_hash,
    build_projection,
    cache_authority_binding,
    callback_payload_identity,
    compile_routine,
    initial_projection,
    integration_candidate,
    node_payload_view,
    node_states_view,
    program_inputs,
    reduce_event,
    requirements_for_node_view,
)
from orchestrator.graph_runtime import GraphDispatchContext
from orchestrator.graph_runtime.dispatch import _semantic_output_records_from_submit_args
from orchestrator.graph_runtime.prompts import (
    summarize_graph_node_prompt,
    _add_evaluated_record_citations,
    _evaluated_record_citations,
    _output_records_for_submit,
    prepare_runner_prompt,
)
from tests.unit.graph_task_unit_harness import durable_event

ROUTINES = Path(__file__).resolve().parents[2] / "routines"
REFUSALS = frozenset({"command_rejected", "callback_rejected_conflict", "callback_rejected_stale"})
CLEANUP_FIELDS = (
    "cleanup_id",
    "snapshot_id",
    "snapshot_ref",
    "tree_sha",
    "commit_sha",
    "node_id",
    "lease_id",
    "lease_generation",
    "snapshot_role",
)

Files = dict[str, bytes]
Check = Callable[[str, list[str], Files], tuple[int, str]]


def routine_source(name: str) -> dict[str, Any]:
    """The shipped routine as plain data, ready for a test to vary."""
    return yaml.safe_load((ROUTINES / name / "routine.yaml").read_text())["routine"]


def passing_check(_name: str, argv: list[str], _files: Files) -> tuple[int, str]:
    return 0, argv[-1] + "\n"


@dataclass
class Turn:
    """One started execution: what the runner sees, and its private checkout."""

    context: GraphDispatchContext
    files: Files
    base: Files

    @property
    def node(self) -> str:
        return self.context.node_id

    @property
    def kind(self) -> str:
        return self.context.node_kind

    @property
    def prompt(self) -> str:
        return prepare_runner_prompt(self.context)[0]

    def packet(self) -> dict[str, Any]:
        """The JSON object the prompt gives a data agent, or a task member."""
        for heading in ("Program input:\n", "Assigned work and mandatory evidence:\n"):
            if heading in self.prompt:
                return json.JSONDecoder().raw_decode(self.prompt.split(heading, 1)[1])[0]
        raise AssertionError(f"{self.node} was given no packet")


Agent = Callable[[Turn], Any]


@dataclass
class ProgramRun:
    """A seeded, started program and everything accepted for it so far."""

    routine: RoutineConfig
    commands: Mapping[str, list[str]]
    specification: str = ""
    seed_files: Files = field(default_factory=dict)
    check: Check = passing_check
    parameters: dict[str, Any] = field(default_factory=dict)
    run_id: str = "program-run"
    clock: FakeClock = field(default_factory=FakeClock)
    ids: SequentialIdGenerator = field(default_factory=SequentialIdGenerator)
    events: list[EventEnvelope] = field(default_factory=list)
    state: GraphProjection = field(default_factory=initial_projection)
    trees: dict[str, Files] = field(default_factory=dict)
    turns: list[Turn] = field(default_factory=list)

    def start(self) -> ProgramRun:
        self.trees["routine-snapshot"] = dict(self.seed_files)
        coding = getattr(self.routine.graph, "preset", None) == "coding-v1"
        config: dict[str, Any] = {
            "_program_commands": {
                name: ProgramCommand(argv=argv).model_dump(mode="json")
                for name, argv in self.commands.items()
            },
            **({"acceptance_command_timeout_seconds": 180} if coding else {}),
            **self.parameters,
        }
        if self.specification:
            config["feature_spec_content"] = self.specification
        self.command(
            "seed_compiled_events",
            {
                "events": compile_routine(
                    self.routine,
                    self.clock,
                    self.ids,
                    run_id=self.run_id,
                    task_units=coding,
                    run_config=config,
                )
            },
        )
        self.command("accept_run", {})
        self.command("start", {})
        return self

    def fork(self) -> ProgramRun:
        """An independent continuation from this point. Accepted facts are immutable."""
        return replace(
            self,
            ids=deepcopy(self.ids),
            events=list(self.events),
            trees=dict(self.trees),
            turns=list(self.turns),
        )

    def command(self, name: str, payload: dict[str, Any]) -> list[EventEnvelope]:
        position = self.events[-1].position if self.events else 0
        emitted = apply_command(
            self.state,
            self.events,
            name,
            payload,
            GraphCommandContext(run_id=self.run_id, current_graph_position=position),
            self.clock,
            self.ids,
        )
        accepted: list[EventEnvelope] = []
        for event in emitted:
            event = durable_event(event, position + 1 + len(accepted))
            self.state = reduce_event(self.state, event, enforce_relationships=True)
            self.events.append(event)
            accepted.append(event)
        return accepted

    # -- one execution -------------------------------------------------------

    def lease(self) -> dict[str, GraphDispatchContext]:
        """Grant every ready node and return the dispatches the runtime would build."""
        granted = self.command(
            "schedule_tick",
            {"max_grants": 10, "lease_seconds": 3600, "base_snapshot_id": "routine-snapshot"},
        )
        return {
            str(event.payload["node_id"]): self._dispatch(event.payload)
            for event in granted
            if event.event_type == "lease_granted"
        }

    def start_ready(self) -> dict[str, Turn]:
        """Grant every ready node and acknowledge that each one started."""
        started: dict[str, Turn] = {}
        for node_id, context in self.lease().items():
            files = self.trees[context.base_snapshot_id]
            if not _runs_command(context):
                self._must(
                    "record_runner_baseline",
                    {
                        **self._boundary(context, files, "baseline"),
                        "lease_base_snapshot_id": context.base_snapshot_id,
                    },
                )
            self._must(
                "acknowledge_start",
                {**_identity(context), "prompt_summary": summarize_graph_node_prompt(context)},
            )
            started[node_id] = Turn(self._refresh(context), dict(files), dict(files))
            self.turns.append(started[node_id])
        return started

    def submit(self, turn: Turn, reply: Any) -> list[EventEnvelope]:
        """Send one reply as the runtime would. Refusals are returned, not raised."""
        if _runs_command(turn.context):
            return self._submit_callback(turn.context, self._command_record(turn, reply))
        context = self._refresh(turn.context)
        records = _authored_records(context, reply)
        snapshot = f"{context.execution_id}-staged"
        records.append(self._file_state(context, turn, snapshot))
        payload = {"output_records": records}
        digest, _size = callback_payload_identity(payload)
        staged = self.command(
            "stage_runner_submission",
            {
                **self._callback(context),
                "payload": payload,
                "payload_hash": digest,
                **self._boundary(context, turn.files, "staged"),
            },
        )
        if _refused(staged):
            return staged
        self.trees[_oid(snapshot)] = dict(turn.files)
        final = self._boundary(context, turn.files, "final")
        self._must(
            "witness_runner_completion",
            {
                **final,
                "staged_payload_hash": digest,
                "staged_payload_size_bytes": _size,
                **{
                    key: value
                    for key, value in self._boundary(context, turn.files, "staged").items()
                    if key.startswith("staged_")
                },
                "staged_boundary_hash": final["boundary_hash"],
                "runner_return_kind": "terminal_answer_completed",
                "close_request_id": _close_request(staged),
            },
        )
        finalized = self.command(
            "finalize_runner_execution", {**final, "callback_payload": payload}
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

    def play(self, agent: Agent, turn: Turn) -> list[EventEnvelope]:
        """Let the agent act in the checkout, then submit what it answered."""
        if _runs_command(turn.context):
            definition = _command_definition(turn.context)
            reply: Any = self.check(str(definition["id"]), definition["argv"], turn.files)
        else:
            reply = agent(turn)
        events = self.submit(turn, reply)
        assert not _refused(events), [e.payload for e in _refused(events)]
        return events

    def drive(self, agent: Agent, *, until: str = "", before: str = "") -> ProgramRun:
        """Play every ready node in turn.

        `until` stops once that node has started. `before` stops while it is still
        ungranted. Without either, the program runs until nothing is ready.
        """
        for _ in range(60):
            if before and before in self.fork().lease():
                return self
            started = self.start_ready()
            if until in started:
                return self
            if not started:
                assert not (until or before), node_states_view(self.state)
                return self
            for turn in started.values():
                self.play(agent, turn)
        raise AssertionError("the program did not settle")

    # -- reading -------------------------------------------------------------

    def seen(self, node_id: str) -> list[Turn]:
        return [turn for turn in self.turns if turn.node == node_id]

    def records(self, record_type: str, producer: str = "") -> list[dict[str, Any]]:
        return [
            event.payload
            for event in self.events
            if event.event_type in {"output_record_accepted", "file_state_accepted"}
            and event.payload.get("record_type") == record_type
            and producer in str(event.payload["producer_node_id"])
        ]

    def replay(self, change: Callable[[EventEnvelope], dict[str, Any] | None]) -> GraphProjection:
        """Rebuild the state after altering payloads. `None` drops the event."""
        history: list[EventEnvelope] = []
        for event in self.events:
            payload = change(event)
            if payload is None:
                continue
            history.append(
                event if payload is event.payload else event.model_copy(update={"payload": payload})
            )
        assert history != self.events, "the change matched no event"
        return build_projection(history)

    # -- the runtime's records -------------------------------------------------

    def _must(self, name: str, payload: dict[str, Any]) -> list[EventEnvelope]:
        events = self.command(name, payload)
        assert not _refused(events), (name, [e.payload for e in _refused(events)])
        return events

    def _refresh(self, context: GraphDispatchContext) -> GraphDispatchContext:
        """The same execution, reading the latest accepted state."""
        return replace(
            context,
            graph_projection=self.state,
            graph_events=list(self.events),
            graph_position=self.events[-1].position,
        )

    def _dispatch(self, lease: dict[str, Any]) -> GraphDispatchContext:
        node_id = str(lease["node_id"])
        node = node_payload_view(self.state, node_id)
        assert node is not None
        task = node.get("task_id")
        return GraphDispatchContext(
            run_id=self.run_id,
            node_id=node_id,
            node_kind=str(node["kind"]),
            node_role=str(node.get("role") or ""),
            node_payload=node,
            requirements=requirements_for_node_view(self.state, node_id),
            worktree_path="/checkout",
            lease_id=str(lease["lease_id"]),
            lease_generation=int(lease["generation"]),
            execution_id=str(lease["execution_id"]),
            base_snapshot_id=str(lease["base_snapshot_id"]),
            dispatch_event_id=f"dispatch-{lease['execution_id']}",
            cache_authority_hash=cache_authority_binding(self.state).hash,
            graph_projection=self.state,
            graph_events=list(self.events),
            runtime_task_id=task if isinstance(task, str) else None,
        )

    def _callback(self, context: GraphDispatchContext) -> dict[str, Any]:
        return {
            **_identity(context),
            "base_snapshot_id": context.base_snapshot_id,
            "observed_graph_position": self.events[-1].position,
            "idempotency_key": f"{context.dispatch_event_id}:submit",
        }

    def _submit_callback(
        self, context: GraphDispatchContext, record: dict[str, Any]
    ) -> list[EventEnvelope]:
        return self.command(
            "submit_callback", {**self._callback(context), "payload": {"output_records": [record]}}
        )

    def _boundary(self, context: GraphDispatchContext, files: Files, role: str) -> dict[str, Any]:
        snapshot = _oid(f"{context.execution_id}-{role}")
        entries = (
            []
            if role == "baseline"
            else [
                {
                    "path": path,
                    "kind": "untracked",
                    "status": "modified",
                    "fingerprint": "sha256:" + hashlib.sha256(content).hexdigest(),
                    "file_type": "file",
                }
                for path, content in _changed(self.seed_files, files).items()
            ]
        )
        commit, tree, _objects = commit_files(snapshot, files)
        return {
            **_identity(context),
            f"{role}_snapshot_id": snapshot,
            f"{role}_snapshot_ref": f"refs/orchestrator/snapshots/{snapshot}",
            f"{role}_commit_sha": commit,
            f"{role}_tree_sha": tree,
            "entries" if role == "baseline" else "boundary_entries": entries,
            "boundary_hash": boundary_manifest_hash(
                tree, entries, (), context.cache_authority_hash
            ),
            "cache_authority_hash": context.cache_authority_hash,
        }

    def _file_state(
        self, context: GraphDispatchContext, turn: Turn, snapshot: str
    ) -> dict[str, Any]:
        snapshot_id = _oid(snapshot)
        commit, tree, _objects = commit_files(snapshot_id, turn.files)
        return {
            "record_id": f"file-state-{context.execution_id}",
            "record_kind": "file_state",
            "record_type": "file_state",
            "producer_node_id": context.node_id,
            "port": "file_state",
            "schema": "FileStateRecord",
            "snapshot_id": snapshot_id,
            "base_snapshot_id": context.base_snapshot_id,
            "verdict": "captured",
            "git": {
                "commit_sha": commit,
                "tree_sha": tree,
                "ref": f"refs/orchestrator/snapshots/{snapshot_id}",
            },
            "paths": [
                {"path": path, "source": "untracked", "classification": "unknown_untracked"}
                for path in _changed(turn.base, turn.files)
            ],
        }

    def _command_record(self, turn: Turn, reply: tuple[int, str]) -> dict[str, Any]:
        context = self._refresh(turn.context)
        exit_code, stdout = reply
        if context.node_payload.get("program_operation"):
            return self._observation(context, turn, stdout)
        definition = _command_definition(context)
        citations = _evaluated_record_citations(context)
        (candidate,) = citations["candidate_record_ids"]
        status = "passed" if exit_code == 0 else "failed"
        record = {
            "record_id": f"check-{context.execution_id}",
            "record_kind": "output",
            "record_type": "check_result",
            "producer_node_id": context.node_id,
            "port": "check_result",
            "schema": "CheckResult",
            "candidate_id": candidate,
            "task_region_id": context.node_payload["task_region_id"],
            "attempt_number": 1,
            "value": {
                "status": status,
                "classification": status,
                "command_id": definition["id"],
                "command_text": " ".join(definition["argv"]),
                "command": definition,
                "worktree_path": "/checkout",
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
                "timeout_seconds": float(definition["timeout_seconds"]),
                "environment_policy": {"cwd": "/checkout", "env": "inherited", "shell": False},
            },
        }
        cited = _add_evaluated_record_citations(record, citations, value=True)
        return CheckResultRecord.model_validate(cited).model_dump(mode="json")

    def _observation(
        self, context: GraphDispatchContext, turn: Turn, stdout: str
    ) -> dict[str, Any]:
        operation = context.node_payload["program_operation"]
        value = json.loads(stdout)
        (record,) = _authored_records(context, value)
        commit, tree, _objects = commit_files(context.base_snapshot_id, turn.files)
        if operation.get("accepted_candidate"):
            accepted = integration_candidate(self.state, context.node_id).git
            commit, tree = accepted.commit_sha, accepted.tree_sha
        output = hashlib.sha256(stdout.encode()).hexdigest()
        record["value"]["provenance"] = {
            "source": "data_command",
            "binding": operation["binding"],
            "command_sha256": program_digest(operation["command"]),
            "execution_id": context.execution_id,
            "input_sha256": program_digest(program_inputs(self.state, context.node_id)),
            "output_sha256": program_digest(value),
            "snapshot_id": context.base_snapshot_id,
            "commit_sha": commit,
            "tree_sha": tree,
            "duration_ms": 1,
            "exit_code": 0,
            "stdout_ref": {
                "artifact_id": f"sha256:{output}",
                "content_hash": f"sha256:{output}",
                "size_bytes": len(stdout),
                "media_type": "application/json",
                "encoding": "utf-8",
                "storage_uri": f"artifact://sha256/{output}",
            },
            "stderr_ref": None,
        }
        return record


def _authored_records(context: GraphDispatchContext, reply: Any) -> list[dict[str, Any]]:
    if context.node_kind == "worker" and not context.node_payload.get("program_operation"):
        return _output_records_for_submit(context, [])
    if context.node_kind == "verifier":
        return _output_records_for_submit(
            context, [(name, grade, reason) for name, (grade, reason) in reply.items()]
        )
    port = "recovery_plan" if context.node_kind == "oversight" else "semantic_artifact"
    return [
        dict(record)
        for record in _semantic_output_records_from_submit_args(context, {"outputs": {port: reply}})
    ]


def _identity(context: GraphDispatchContext) -> dict[str, Any]:
    return {
        "node_id": context.node_id,
        "execution_id": context.execution_id,
        "lease_id": context.lease_id,
        "lease_generation": context.lease_generation,
    }


def _runs_command(context: GraphDispatchContext) -> bool:
    return context.node_kind == "check"


def _command_definition(context: GraphDispatchContext) -> dict[str, Any]:
    return dict(context.node_payload["command_definition"])


def _refused(events: list[EventEnvelope]) -> list[EventEnvelope]:
    return [event for event in events if event.event_type in REFUSALS]


def _close_request(staged: list[EventEnvelope]) -> str:
    return next(
        str(event.payload["close_request_id"])
        for event in staged
        if event.event_type == "runner_close_requested"
    )


def _changed(before: Files, after: Files) -> Files:
    return {path: after[path] for path in sorted(after) if before.get(path) != after[path]}


def _oid(text: str, length: int = 64) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:length]


def commit_files(message: str, files: Files) -> tuple[str, str, dict[str, bytes]]:
    """The commit and tree Git gives this checkout, and every object they need."""
    objects: dict[str, bytes] = {}

    def store(kind: str, body: bytes) -> str:
        raw = f"{kind} {len(body)}\0".encode() + body
        oid = hashlib.sha1(raw).hexdigest()
        objects[oid] = raw
        return oid

    def tree(prefix: str) -> str:
        entries: dict[str, tuple[str, str]] = {}
        for path, content in files.items():
            if path.startswith(prefix):
                name, nested, _rest = path[len(prefix) :].partition("/")
                if not nested:
                    entries[name] = ("100644", store("blob", content))
                elif name + "/" not in entries:
                    entries[name + "/"] = ("40000", tree(f"{prefix}{name}/"))
        return store(
            "tree",
            b"".join(
                f"{mode} {name.rstrip('/')}\0".encode() + bytes.fromhex(oid)
                for name, (mode, oid) in sorted(entries.items())
            ),
        )

    tree_sha = tree("")
    author = "Harness <harness@example.com> 0 +0000"
    body = f"tree {tree_sha}\nauthor {author}\ncommitter {author}\n\n{message}\n"
    return store("commit", body.encode()), tree_sha, objects
