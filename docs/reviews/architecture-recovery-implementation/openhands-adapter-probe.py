import asyncio
import json
import tempfile
import threading
from pathlib import Path
from openhands.sdk.mcp import create_mcp_tools
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    FakeClock,
    SequentialIdGenerator,
    output_record_payloads_view,
    projection_to_checkpoint,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    GraphEventStore,
    GraphMcpExecutionRegistry,
    StaticGraphAgentFactory,
)
from orchestrator.runners import OpenHandsAgent
from tests.integration.test_graph_decision_runtime import (
    _init_repo,
    _ordered_work_result_seed_events,
    _events_for_runner,
    _listening_graph_mcp,
)


async def main():
    root = Path(tempfile.mkdtemp(prefix="architecture-openhands-adapter-")).resolve()
    repo = root / "repo"
    _init_repo(repo)
    engine = create_engine(root / "state.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    run_id = "actual-openhands-adapter"
    events = [
        e.model_copy(update={"run_id": run_id, "payload": {**e.payload, "run_id": run_id}})
        for e in _events_for_runner(
            _ordered_work_result_seed_events(include_semantic_output=False),
            AgentRunnerType.OPENHANDS_LOCAL,
        )
    ]
    result = await controller.handle_command(run_id, 0, "seed_compiled_events", {"events": events})
    for command, payload in [
        ("accept_run", {}),
        ("start", {}),
        (
            "schedule_tick",
            {
                "base_snapshot_id": "work-result-base",
                "max_grants": 1,
                "priorities": {"worker-core": 100},
                "lease_seconds": 60,
            },
        ),
    ]:
        result = await controller.handle_command(
            run_id, result.projection_position, command, payload
        )
    item = next(
        i
        for i in result.outbox_items
        if i.kind == "agent_dispatch" and i.payload.get("node_id") == "worker-core"
    )
    facts = {}
    paused = threading.Event()
    finished = threading.Event()
    context_holder = []

    class Conversation:
        conversation_stats = None

        def __init__(self, *, agent, workspace, **kwargs):
            self.agent = agent
            self.workspace = workspace

        def send_message(self, message):
            facts["prompt_contains_url"] = context_holder[0].graph_mcp_url in message

        def pause(self):
            paused.set()

        def run(self):
            config = self.agent.mcp_config
            url = context_holder[0].graph_mcp_url
            assert config["mcpServers"]["orchestrator-graph-exec"]["url"] == url
            facts["exact_configured_url"] = url
            Path(self.workspace, "local-proof.txt").write_text("actual adapter scoped submission\n")
            with create_mcp_tools(config, timeout=15) as client:
                facts["listed_tools"] = [t.name for t in client.tools]
                assert len(facts["listed_tools"]) == 1 and facts["listed_tools"][0].endswith(
                    "submit"
                )
                denied = client.call_async_from_sync(
                    client.call_tool_mcp, name="graph_grade", arguments={}, timeout=15
                )
                assert denied.isError
                facts["undeclared_tool_rejected"] = True
                args = {
                    "outputs": {
                        "decision": {"status": "ready", "summary": "actual local adapter proof"}
                    }
                }
                first = client.call_async_from_sync(
                    client.call_tool_mcp, name="submit", arguments=args, timeout=15
                )
                assert not first.isError, first
                facts["first_response"] = first.model_dump(mode="json")
                second = client.call_async_from_sync(
                    client.call_tool_mcp, name="submit", arguments=args, timeout=15
                )
                assert not second.isError, second
                facts["duplicate_response"] = second.model_dump(mode="json")
            finished.set()

    class Runner:
        def __init__(self):
            self.agent = OpenHandsAgent(
                api_key="unused-no-model-probe", tools=[], conversation_factory=Conversation
            )

        @property
        def info(self):
            return self.agent.info

        @property
        def execution_close_capability(self):
            return self.agent.execution_close_capability

        async def execute(self, context, *args, **kwargs):
            context_holder.append(context)
            return await self.agent.execute(context, *args, **kwargs)

        async def request_execution_close(self, request):
            return await self.agent.request_execution_close(request)

        async def cancel(self):
            await self.agent.cancel()

    runner = Runner()
    registry = GraphMcpExecutionRegistry()
    store = FilesystemArtifactStore(root / "artifacts")
    async with _listening_graph_mcp(registry) as base:
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(
                AgentRunnerType.OPENHANDS_LOCAL, runner_builder=lambda *args, **kwargs: runner
            ),
            graph_mcp_registry=registry,
            base_url=base,
            worktree_path=repo,
            artifact_store=store,
        )
        await executor.dispatch(item)
        await executor.wait_for_all(timeout_seconds=30)
    async with sessions() as session:
        durable = await GraphEventStore(session).read_run(run_id)
    projection = await controller.read_projection(run_id)
    facts["durable_event_types"] = [e.event_type for e in durable]
    facts["decision_records"] = [
        r.model_dump(mode="json")
        for r in output_record_payloads_view(projection).values()
        if r.record_type == "decision_answer"
    ]
    facts["thread_finished"] = finished.is_set()
    facts["pause_observed"] = paused.is_set()
    facts["root"] = str(root)
    facts["model_calls"] = 0
    assert finished.is_set() and paused.is_set(), facts
    assert (
        "runner_submission_staged" in facts["durable_event_types"]
        and "runner_execution_finalized" in facts["durable_event_types"]
    ), facts
    assert len(facts["decision_records"]) == 1, facts
    await engine.dispose()
    restarted_engine = create_engine(root / "state.db")
    restarted = GraphController(
        create_session_factory(restarted_engine),
        FakeClock(),
        SequentialIdGenerator(),
        auto_dispatch=False,
    )
    again = await restarted.read_projection(run_id)
    facts["serialization_diagnostics"] = {}
    for group_name in type(projection).model_fields:
        value = getattr(projection, group_name)
        if hasattr(value, "model_dump"):
            try:
                value.model_dump()
                facts["serialization_diagnostics"][group_name] = "python serialization succeeds"
            except (TypeError, ValueError) as error:
                facts["serialization_diagnostics"][group_name] = str(error)
    Path(
        "docs/reviews/architecture-recovery-implementation/openhands-adapter-interim.json"
    ).write_text(json.dumps(facts, indent=2) + "\n")
    facts["restart_projection_equal"] = projection_to_checkpoint(
        projection
    ) == projection_to_checkpoint(again)
    assert facts["restart_projection_equal"]
    await restarted_engine.dispose()
    Path(
        "docs/reviews/architecture-recovery-implementation/openhands-adapter-evidence.json"
    ).write_text(json.dumps(facts, indent=2) + "\n")
    print(
        json.dumps(
            {
                "staged_and_finalized": True,
                "duplicate_acknowledged": True,
                "scoped": True,
                "thread_joined": finished.is_set(),
                "restart_equal": True,
                "root": str(root),
            }
        )
    )


asyncio.run(main())
