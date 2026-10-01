"""Reliable-plan worker instructions survive controller acceptance and SQL replay."""

from pathlib import Path

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType
from orchestrator.db import (
    GraphProjectionCheckpointModel,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import (
    Actor,
    ActorKind,
    FakeClock,
    PatchCommandContext,
    SequentialIdGenerator,
    build_projection,
    compile_batch_decision,
    node_payload_view,
    projection_to_checkpoint,
    projection_from_checkpoint,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    StaticGraphAgentFactory,
    assemble_graph_dispatch_context,
    GraphEventStore,
    render_graph_node_prompt,
)
from orchestrator.runners import seed_default_agents
from tests.integration.test_graph_decision_runtime import _ordered_decision_seed_events


async def _assert_stored_worker_prompt(
    sessions: async_sessionmaker[AsyncSession],
    *,
    run_id: str,
    worker_id: str,
    notes: str,
    worktree: Path,
    expected_position: int,
    replayed: bool,
) -> None:
    async with sessions() as session:
        store = GraphEventStore(session)
        projection, tail, position = await store.load_projection_with_tail(run_id)
        checkpoint = await store.read_projection_checkpoint(run_id)
        assert checkpoint is not None
        assert checkpoint.projection == projection
        assert position == expected_position
        assert bool(tail) == replayed
        payload = node_payload_view(projection, worker_id)
        assert payload is not None
        assert payload.get("implementation_notes") == notes
        context = GraphDispatchContext(
            run_id=run_id,
            node_id=worker_id,
            node_kind="worker",
            node_payload=payload,
            requirements=[],
            worktree_path=str(worktree),
            lease_id="worker-lease",
            lease_generation=1,
            execution_id="worker-execution",
            base_snapshot_id="notes-base",
            dispatch_event_id="worker-dispatch",
            graph_projection=projection,
            graph_events=tail,
            graph_position=position,
        )
        prompt = render_graph_node_prompt(context)
        assert notes in prompt
        assert prompt.count(notes) == 1


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_controller_accepted_batch_notes_survive_sql_and_worker_prompt(
    tmp_path: Path,
) -> None:
    notes = "Use the existing parser; preserve its escaped delimiters."
    run_id = "notes-retention"
    engine = create_engine(tmp_path / "notes.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as session:
        await seed_default_agents(session)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    try:
        events = [
            event.model_copy(
                update={
                    "run_id": run_id,
                    "payload": {
                        **event.payload,
                        **({"run_id": run_id} if "run_id" in event.payload else {}),
                    },
                }
            )
            for event in _ordered_decision_seed_events(AgentRunnerType.CODEX_SERVER)
        ]
        # The reusable decision fixture predates the all-node cache carrier contract.
        cache_hash = next(
            event.payload["cache_authority_hash"]
            for event in events
            if event.event_type == "node_created" and event.payload.get("node_id") == "root"
        )
        events = [
            event.model_copy(
                update={"payload": {**event.payload, "cache_authority_hash": cache_hash}}
            )
            if event.event_type == "node_created"
            else event
            for event in events
        ]
        seeded = await controller.handle_command(
            run_id, 0, "seed_compiled_events", {"events": events}
        )
        assert not any(event.event_type == "command_rejected" for event in seeded.events)
        accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
        started = await controller.handle_command(run_id, accepted.projection_position, "start")
        scheduled = await controller.handle_command(
            run_id,
            started.projection_position,
            "schedule_tick",
            {
                "base_snapshot_id": "notes-base",
                "max_grants": 1,
                "priorities": {"planner-plan": 100},
            },
        )
        projection = await controller.read_projection(run_id)
        compiled = compile_batch_decision(
            projection,
            node_id="planner-plan",
            decision_request_id="notes-decision",
            base_graph_position=scheduled.projection_position,
            answer={"disposition": "proceed", "implementation_notes": notes},
        )
        worker = next(
            operation["node"]
            for operation in compiled.ops
            if operation.get("op") == "create_node"
            and operation["node"].get("kind") == "worker"
            and operation["node"].get("semantic_stage") == "effectful_batch"
        )
        assert worker["implementation_notes"] == notes
        result = await controller.handle_command(
            run_id,
            scheduled.projection_position,
            "submit_patch",
            {
                "patch_id": compiled.patch_id,
                "base_graph_position": compiled.base_graph_position,
                "ops": list(compiled.ops),
            },
            context=PatchCommandContext(
                run_id=run_id,
                current_graph_position=scheduled.projection_position,
                actor=Actor(kind=ActorKind.CONTROLLER),
                proposed_by_node_id="planner-plan",
                actor_role="planner",
            ),
        )
        assert any(event.event_type == "graph_patch_accepted" for event in result.events), [
            (event.event_type, event.payload) for event in result.events
        ]
        # First consume the checkpoint produced by canonical controller acceptance.
        await _assert_stored_worker_prompt(
            sessions,
            run_id=run_id,
            worker_id=worker["node_id"],
            notes=notes,
            worktree=tmp_path,
            expected_position=result.projection_position,
            replayed=False,
        )
        # Then force a cold replay in a fresh session.
        async with sessions() as session:
            async with session.begin():
                await session.execute(
                    delete(GraphProjectionCheckpointModel).where(
                        GraphProjectionCheckpointModel.run_id == run_id
                    )
                )
        await _assert_stored_worker_prompt(
            sessions,
            run_id=run_id,
            worker_id=worker["node_id"],
            notes=notes,
            worktree=tmp_path,
            expected_position=result.projection_position,
            replayed=True,
        )
        async with sessions() as session:
            async with session.begin():
                store = GraphEventStore(session)
                full_events = await store.read_run(run_id)
                stored_worker = next(
                    event
                    for event in full_events
                    if event.event_type == "node_created"
                    and event.payload.get("node_id") == worker["node_id"]
                )
                assert stored_worker.payload["implementation_notes"] == notes
                # Reproduce an otherwise valid checkpoint from the old retention contract.
                old_events = [
                    event.model_copy(
                        update={
                            "payload": {
                                key: value
                                for key, value in event.payload.items()
                                if key != "implementation_notes"
                            }
                        }
                    )
                    for event in full_events
                ]
                old_projection = build_projection(old_events)
                assert "implementation_notes" not in (
                    node_payload_view(old_projection, worker["node_id"]) or {}
                )
                old_checkpoint = projection_to_checkpoint(
                    old_projection, position=result.projection_position
                )
                assert projection_from_checkpoint(old_checkpoint) == old_projection
                old_checkpoint["source_fingerprint"] = "0" * 64
                owner = await session.get(GraphProjectionCheckpointModel, run_id)
                assert owner is not None
                owner.envelope = old_checkpoint
                owner.checksum = old_checkpoint["checksum"]
        # The real store invalidates the old fingerprint, rebuilds and persists the repaired cache.
        await _assert_stored_worker_prompt(
            sessions,
            run_id=run_id,
            worker_id=worker["node_id"],
            notes=notes,
            worktree=tmp_path,
            expected_position=result.projection_position,
            replayed=True,
        )
        await _assert_stored_worker_prompt(
            sessions,
            run_id=run_id,
            worker_id=worker["node_id"],
            notes=notes,
            worktree=tmp_path,
            expected_position=result.projection_position,
            replayed=False,
        )
        dispatched = await controller.handle_command(
            run_id,
            result.projection_position,
            "schedule_tick",
            {
                "base_snapshot_id": "notes-base",
                "max_grants": 1,
                "priorities": {worker["node_id"]: 100},
            },
        )
        item = next(
            item
            for item in dispatched.outbox_items
            if item.kind == "agent_dispatch" and item.payload.get("node_id") == worker["node_id"]
        )
        dispatch_context = await assemble_graph_dispatch_context(
            sessions, item, worktree_path=str(tmp_path)
        )
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER),
            worktree_path=tmp_path,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        execution_prompt = executor._execution_context(dispatch_context).prompt
        assert notes in execution_prompt
        assert execution_prompt.count(notes) == 1
    finally:
        await engine.dispose()
