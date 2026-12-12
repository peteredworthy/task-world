"""Join one execution's durable adapter facts to its canonical graph evidence.

The execution key is authoritative. Unit/revision are guards, never guesses
from the current step. Reads are pinned to one global event position and have
bounded SQL rows and bytes. No step view, checkpoint, or file hydration.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import EventV2Model as Event
from orchestrator.graph import StoredArtifactRef
from orchestrator.graph_runtime.store import (
    GRAPH_JSON_ARRAY_ITEMS,
    GRAPH_JSON_OBJECT_ENTRIES,
    GRAPH_RESPONSE_BYTES,
    GRAPH_STRING_BYTES,
    bound_graph_json,
    graph_aggregate_id,
    json_utf8_byte_length,
)
from orchestrator.workflow import GraphRunnerEvidenceObserved

_MAX_RECORDS = 32
_MAX_ITEMS = 12
_MAX_FACT_BYTES = 65_536


class GraphExecutionTrace(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    unit_id: str | None
    revision: int | None
    execution_id: str
    node_id: str
    lease_id: str
    event_position: int
    start_position: int | None
    packet: StoredArtifactRef | None
    turn: StoredArtifactRef | None
    thread_id: str | None
    turn_id: str | None
    delivery: Literal["acknowledged", "sent", "unavailable"]
    input_ports: dict[str, list[str]]
    bound_records: dict[str, Any]
    revision_feedback: dict[str, Any]
    source_record_ids: list[str]
    reason: str | None
    rules: list[dict[str, Any]]
    findings: list[dict[str, Any]]
    checks: list[dict[str, Any]]
    commands: list[dict[str, Any]]
    callbacks: list[dict[str, Any]]
    submitted_record_ids: list[str]
    citations: list[dict[str, Any]]
    changed_paths: list[str]
    file_states: list[dict[str, Any]]
    next_action: str
    next_position: int | None
    omissions: list[str]


def _fact(path: str) -> Any:
    return func.json_extract(Event.payload, f"$.payload.{path}")


def _bounded(value: Any) -> Any:
    return case((json_utf8_byte_length(value) <= _MAX_FACT_BYTES, value), else_=None)


def _identities(values: list[str], field: str, omissions: list[str]) -> list[str]:
    """An ID is atomic. Never replace one with truncation metadata or a digest."""
    kept = [
        value
        for value in values[:GRAPH_JSON_ARRAY_ITEMS]
        if len(value.encode()) <= GRAPH_STRING_BYTES
    ]
    if len(kept) != len(values):
        omissions.append(f"{field} shortened by graph read budget")
    return kept


async def _transport(
    session: AsyncSession,
    run_id: str,
    execution_id: str,
    through: int,
    omissions: list[str],
) -> list[GraphRunnerEvidenceObserved]:
    rank = func.row_number().over(
        partition_by=func.json_extract(Event.payload, "$.stage"), order_by=Event.position.desc()
    )
    rows = (
        select(Event.position, _bounded(Event.payload).label("data"), rank.label("rank"))
        .where(
            Event.aggregate_id == run_id,
            Event.event_type == "graph_runner_evidence_observed",
            Event.position <= through,
            func.json_extract(Event.payload, "$.execution_id") == execution_id,
        )
        .subquery()
    )
    receipts: list[GraphRunnerEvidenceObserved] = []
    for row in await session.execute(
        select(rows).where(rows.c.rank <= _MAX_ITEMS + 1).order_by(rows.c.position)
    ):
        if row.rank > _MAX_ITEMS or row.data is None:
            omissions.append(f"transport observation at {row.position} exceeds read limit")
            continue
        receipts.append(GraphRunnerEvidenceObserved.model_validate_json(row.data))
    return receipts


async def read_graph_execution_trace(
    session: AsyncSession,
    run_id: str,
    execution_id: str,
    *,
    unit_id: str | None = None,
    revision: int | None = None,
) -> GraphExecutionTrace | None:
    omissions: list[str] = []
    through = int(await session.scalar(select(func.max(Event.position))) or 0)
    receipts = await _transport(session, run_id, execution_id, through, omissions)
    packet = next((item for item in receipts if item.stage == "packet"), None)
    if packet is None:
        return None
    if unit_id is not None and packet.unit_id != unit_id:
        return None
    if revision is not None and packet.revision != revision:
        return None
    sent = next((item for item in receipts if item.stage == "turn_sent"), None)
    ack = next(
        (
            item
            for item in receipts
            if item.stage == "turn_acknowledged"
            and sent is not None
            and item.thread_id == sent.thread_id
        ),
        None,
    )
    commands: list[dict[str, Any]] = []
    callbacks: list[dict[str, Any]] = []
    for item in receipts:
        if ack is None or item.thread_id != ack.thread_id or item.turn_id != ack.turn_id:
            continue
        if item.stage == "command":
            commands.append(
                dict(
                    item_id=item.item_id,
                    turn_id=item.turn_id,
                    command=item.artifact,
                    exit_code=item.exit_code,
                    output=item.companion,
                )
            )
        elif item.stage == "callback":
            callbacks.append(
                dict(
                    request_id=item.request_id,
                    turn_id=item.turn_id,
                    tool=item.tool,
                    success=item.success,
                    request=item.artifact,
                    response=item.companion,
                )
            )

    graph = (Event.aggregate_id == graph_aggregate_id(run_id), Event.position <= through)

    async def first(
        event_type: str, *conditions: Any, value: Any = None
    ) -> tuple[int | None, dict[str, Any]]:
        expr = value if value is not None else func.json_extract(Event.payload, "$.payload")
        row = (
            await session.execute(
                select(Event.version, _bounded(expr).label("data"))
                .where(*graph, Event.event_type == event_type, *conditions)
                .order_by(Event.version)
                .limit(1)
            )
        ).first()
        if row is None:
            return None, {}
        if row.data is None:
            omissions.append(f"{event_type} at graph position {row.version} exceeds read limit")
            return row.version, {}
        return row.version, json.loads(row.data)

    start, summary = await first(
        "node_state_changed",
        _fact("trigger") == "runtime_start_acknowledged",
        _fact("prompt_summary.lease.execution_id") == execution_id,
        _fact("prompt_summary.lease.lease_id") == packet.lease_id,
        value=_fact("prompt_summary"),
    )
    _, callback = await first(
        "callback_accepted",
        _fact("execution_id") == execution_id,
        _fact("lease_id") == packet.lease_id,
    )
    opened: dict[str, Any] = {}
    action, next_position = "unavailable", None
    if packet.unit_id is not None and packet.revision is not None:
        _, opened = await first(
            "task_revision_opened",
            _fact("unit_id") == packet.unit_id,
            _fact("revision") == packet.revision,
        )
        following = (
            await session.execute(
                select(Event.version, Event.event_type)
                .where(
                    *graph,
                    _fact("unit_id") == packet.unit_id,
                    Event.version > (start or 0),
                    Event.event_type.in_(
                        (
                            "task_unit_closed",
                            "task_revision_opened",
                            "task_revision_escalated",
                            "task_revision_exhausted",
                        )
                    ),
                )
                .order_by(Event.version)
                .limit(1)
            )
        ).first()
        if following is not None:
            action, next_position = following.event_type.removeprefix("task_"), following.version

    sources: list[str] = opened.get("source_record_ids", [])
    submitted: list[str] = callback.get("record_ids", [])
    inputs: dict[str, list[str]] = summary.get("input_ports", {})
    selected = list(
        dict.fromkeys([*sources, *submitted, *(r for port in inputs.values() for r in port)])
    )
    if len(selected) > _MAX_RECORDS:
        omissions.append(f"only the first {_MAX_RECORDS} record IDs were resolved")
    facts = await _resolve_records(session, graph, selected[:_MAX_RECORDS], omissions)
    reason = opened.get("reason")
    if packet.unit_id is None and submitted and callback.get("node_id") == packet.node_id:
        # A generic data program may also have a schema named "audit". Only
        # expose the public finding of a frozen feature audit for this turn.
        audit_node, _ = await first(
            "node_created",
            _fact("node_id") == packet.node_id,
            _fact("program_operation.purpose") == "audit",
            value=func.json_object(),
        )
        if audit_node is not None:
            position, finding = await first(
                "output_record_accepted",
                _fact("record_id").in_(submitted[:_MAX_RECORDS]),
                _fact("producer_node_id") == packet.node_id,
                _fact("value.provenance.execution_id") == execution_id,
                _fact("record_type") == "semantic_artifact",
                _fact("value.schema_id") == "audit",
                _fact("value.authority_status") == "accepted",
                _fact("value.validation_status") == "validated",
                _fact("value.content.verdict") == "failed",
                value=func.json_object(
                    "record_id",
                    _fact("record_id"),
                    "outcome",
                    _fact("value.content.verdict"),
                    "reason",
                    _fact("value.content.reason"),
                    "coverage",
                    _fact("value.content.coverage"),
                ),
            )
            if position is not None and finding:
                reason = finding["reason"]
                if isinstance(reason, str) and len(reason.encode()) > GRAPH_STRING_BYTES:
                    omissions.append("audit reason shortened by graph read budget")
                    reason = reason.encode()[:GRAPH_STRING_BYTES].decode(errors="ignore")
                facts["findings"].append({**finding, "position": position, "reason": reason})
                # A later plan may belong to an independent integration check.
                # Report a transition only when this record actually opened it.
                patch_position, patch = await first(
                    "graph_patch_accepted",
                    Event.version > position,
                    _fact("operation_key") == finding["record_id"],
                    _fact("proposed_by_node_id") == packet.node_id,
                    value=func.json_object("patch_id", _fact("patch_id")),
                )
                if patch_position is not None and patch.get("patch_id"):
                    planner, _ = await first(
                        "node_created",
                        Event.version > patch_position,
                        _fact("patch_id") == patch["patch_id"],
                        _fact("program_operation.purpose") == "proposal",
                        value=func.json_object(),
                    )
                    if planner is not None:
                        action, next_position = "replanning_opened", patch_position
    if len(inputs) > GRAPH_JSON_OBJECT_ENTRIES:
        omissions.append("input ports shortened by graph read budget")
    body: dict[str, Any] = {
        "input_ports": {
            port: _identities(inputs[port], "input bindings", omissions)
            for port in sorted(inputs)[:GRAPH_JSON_OBJECT_ENTRIES]
        },
        "bound_records": summary.get("bound_records", {}),
        "revision_feedback": summary.get("revision_feedback", {}),
        "source_record_ids": _identities(sources, "source records", omissions),
        "submitted_record_ids": _identities(submitted, "submitted records", omissions),
        **facts,
    }
    body["changed_paths"] = _identities(body["changed_paths"], "paths", omissions)
    for key, values in body.items():
        bounded = bound_graph_json(values)
        if bounded["truncated"]:
            omissions.append(f"{key} shortened by graph read budget")
        body[key] = bounded["value"]
        if len(json.dumps(body[key]).encode()) > 12_288:
            omissions.append(f"{key} exceeds section byte limit")
            body[key] = {} if isinstance(values, dict) else []

    trace = GraphExecutionTrace(
        run_id=run_id,
        execution_id=execution_id,
        node_id=packet.node_id,
        lease_id=packet.lease_id,
        unit_id=packet.unit_id,
        revision=packet.revision,
        event_position=through,
        start_position=start,
        packet=packet.artifact,
        turn=sent.artifact if sent else None,
        thread_id=sent.thread_id if sent else None,
        turn_id=ack.turn_id if ack else None,
        delivery="acknowledged" if ack else "sent" if sent else "unavailable",
        reason=reason,
        commands=commands,
        callbacks=callbacks,
        next_action=action,
        next_position=next_position,
        omissions=omissions,
        **body,
    )
    if len(trace.model_dump_json().encode()) > GRAPH_RESPONSE_BYTES:
        return trace.model_copy(
            update={
                "commands": [],
                "callbacks": [],
                "omissions": [*omissions, "transport details exceed response byte limit"],
            }
        )
    return trace


async def _resolve_records(
    session: AsyncSession,
    graph: tuple[Any, ...],
    ids: list[str],
    omissions: list[str],
) -> dict[str, Any]:
    """Project only public facts. Never select prompt bytes, command output, or diff bodies."""
    rules: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    paths: list[str] = []
    citations: list[dict[str, Any]] = []
    judgments: list[str] = []
    fields = func.json_object(
        "paths",
        _fact("paths"),
        "snapshot_id",
        _fact("snapshot_id"),
        "base_snapshot_id",
        _fact("base_snapshot_id"),
        "manifest",
        _fact("paths_manifest_ref"),
        "text",
        _fact("value.text"),
        "priority",
        _fact("value.priority"),
        "grades",
        _fact("value.grades"),
        "reason",
        _fact("value.reason"),
        "outcome",
        _fact("outcome"),
        "judgment",
        _fact("value.judgment_artifact_record_id"),
        "command_id",
        _fact("value.command_id"),
        "exit_code",
        _fact("value.exit_code"),
        "status",
        _fact("value.status"),
        "classification",
        _fact("value.classification"),
        "stdout_ref",
        _fact("value.stdout_ref"),
        "stderr_ref",
        _fact("value.stderr_ref"),
        "candidate_id",
        _fact("candidate_id"),
        "evaluated",
        _fact("evaluated_record_ids"),
    )
    for row in await session.execute(
        select(
            Event.version,
            _fact("record_type").label("kind"),
            _fact("record_id").label("rid"),
            _bounded(fields).label("data"),
        )
        .where(
            *graph,
            Event.event_type.in_(("output_record_accepted", "file_state_accepted")),
            _fact("record_id").in_(ids),
            _fact("record_type").in_(
                ("requirement_record", "verification_report", "check_result", "file_state")
            ),
        )
        .order_by(Event.version)
        .limit(_MAX_RECORDS)
    ):
        base = {"record_id": row.rid, "position": row.version}
        if row.data is None:
            omissions.append(f"{row.rid} at graph position {row.version} exceeds read limit")
            continue
        fact = json.loads(row.data)
        if row.kind == "requirement_record":
            rules.append({**base, "text": fact["text"], "priority": fact["priority"]})
        elif row.kind == "file_state":
            files.append(
                {
                    **base,
                    "snapshot_id": fact["snapshot_id"],
                    "base_snapshot_id": fact["base_snapshot_id"],
                    "manifest": fact["manifest"],
                }
            )
            entries: list[dict[str, Any]] = fact["paths"] or []
            paths.extend(
                entry["path"] for entry in entries if entry.get("classification") != "tool_cache"
            )
            if fact["manifest"]:
                omissions.append(f"{row.rid} paths recorded separately in manifest")
        elif row.kind == "verification_report":
            findings.append(
                {
                    **base,
                    **{
                        k: fact[k]
                        for k in ("grades", "reason", "outcome", "candidate_id", "judgment")
                    },
                }
            )
            if fact["judgment"]:
                judgments.append(fact["judgment"])
        elif row.kind == "check_result":
            checks.append(
                {
                    **base,
                    **{
                        k: fact[k]
                        for k in (
                            "command_id",
                            "status",
                            "exit_code",
                            "classification",
                            "stdout_ref",
                            "stderr_ref",
                        )
                    },
                }
            )
        if fact["evaluated"]:
            citations.append(
                {**base, "source": "canonical_evaluation", "record_ids": fact["evaluated"]}
            )

    if judgments:
        content = func.coalesce(
            _fact("value.content"), _fact("value.artifact_validation.validated_json")
        )
        for row in await session.execute(
            select(Event.version, _fact("record_id").label("rid"), _bounded(content).label("data"))
            .where(
                *graph,
                Event.event_type == "output_record_accepted",
                _fact("record_id").in_(judgments),
            )
            .order_by(Event.version)
            .limit(_MAX_RECORDS)
        ):
            if row.data is None:
                omissions.append(f"{row.rid} at graph position {row.version} unavailable")
                continue
            judgment = json.loads(row.data)
            base = {"record_id": row.rid, "position": row.version}
            rules.extend({**base, **rule} for rule in judgment["obligations"])
            for finding in judgment["findings"]:
                findings.append({**base, **finding})
                citations.append(
                    {
                        **base,
                        "source": "authored_finding",
                        "obligation": finding["obligation"],
                        "record_ids": [
                            judgment["evidence_aliases"][alias] for alias in finding["evidence"]
                        ],
                    }
                )

    return dict(
        rules=rules,
        findings=findings,
        checks=checks,
        file_states=files,
        changed_paths=paths,
        citations=citations,
    )
