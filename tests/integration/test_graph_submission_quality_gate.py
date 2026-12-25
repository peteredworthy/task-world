"""Product-path proof for pre-staging graph submission quality gates."""

from __future__ import annotations

import asyncio
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, RunStatus, RoutineConfig, load_routine_from_path
from orchestrator.db import (
    GraphSubmissionGateAuditModel,
    GraphSubmissionGateAuditRepository,
    RunModel,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    PatchCommandContext,
    compile_routine,
    execution_attempts_view,
    leases_view,
    node_states_view,
    reliable_plan_assignment_carrier,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphEventStore,
    OutboxDispatcher,
    SelectedRunnerGraphToolCatalog,
    StaticGraphAgentFactory,
    SubmissionGateBaseline,
    SubmissionGateCommand,
    capture_submission_gate_baseline,
    enforce_submission_quality_gate,
)
from tests.unit.graph_test_utils import canonical_event_payload
from orchestrator.runners.types import (
    AgentRunnerInfo,
    AgentMetadataCallback,
    ChecklistUpdateCallback,
    EscalationCallback,
    ExecutionContext,
    ExecutionResult,
    GradeCallback,
    LogLineCallback,
    SubmitCallback,
)
from orchestrator.runners import (
    seed_default_agents,
    ReliablePlanToolPreflightError,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
    RunnerRuntimeObservationCapability,
    SubmissionAcknowledgement,
    SubmissionInvocation,
    SubmissionRejectedError,
)
from orchestrator.runners import RELIABLE_PLAN_REQUIRED_TOOL_NAMES
from tests.integration.test_graph_runner_e2e import (
    AgentFactory,
    FixedClock,
    GradingAgent,
    SequentialIds,
    SubmitAgent,
    _init_repo,
    _read_events,
    _schedule_dispatch_and_wait,
    _seed_active_run,
)
from tests.integration.git_helpers import _commit_file


def test_openhands_local_reliable_plan_preflight_uses_graph_mcp_catalog() -> None:
    context = ExecutionContext(
        run_id="run-openhands-reliable-plan",
        task_id="planner",
        working_dir="/tmp",
        prompt="Construct the reliable plan",
        requirements=["R1"],
        available_tools=list(RELIABLE_PLAN_REQUIRED_TOOL_NAMES),
        required_tools=tuple(RELIABLE_PLAN_REQUIRED_TOOL_NAMES),
    )
    catalog = SelectedRunnerGraphToolCatalog(AgentRunnerType.OPENHANDS_LOCAL, {})

    catalog.preflight(context, graph_mcp_available=True)

    with pytest.raises(ReliablePlanToolPreflightError, match="graph MCP registry is unavailable"):
        catalog.preflight(context, graph_mcp_available=False)


async def _seed_read_only_discovery(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: str,
    clock: FixedClock,
    ids: SequentialIds,
) -> GraphController:
    routine_path = Path("routines/dynamic-graph-feature/routine.yaml")
    routine = load_routine_from_path(routine_path)
    compiled = compile_routine(
        routine,
        clock,
        ids,
        run_id=run_id,
        source_path=str(routine_path),
        run_config={
            "feature_spec_path": "docs/spec.md",
            "acceptance_command": "exit 97",
        },
    )
    compiled = [
        event.model_copy(update={"payload": {**event.payload, "state": "completed"}})
        if event.event_type == "node_created" and event.payload.get("node_id") == "planner-s-01"
        else event
        for event in compiled
    ]
    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    seeded = await controller.handle_command(
        run_id,
        0,
        "seed_compiled_events",
        {"events": compiled},
    )
    accepted = await controller.handle_command(run_id, seeded.projection_position, "accept_run")
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    patched = await controller.handle_command(
        run_id,
        started.projection_position,
        "submit_patch",
        {
            "patch_id": "read-only-discovery",
            "base_graph_position": started.projection_position,
            "macro_invocations": [
                {
                    "macro": "create_discovery_region",
                    "args": {
                        "region_id": "discovery",
                        "worker_id": "worker-discovery",
                        "semantic_schema_id": "reliable-plan-implementation-plan",
                        "semantic_schema_version": 1,
                        "objective": "Discover the implementation plan.",
                        "acceptance": ["plan is complete"],
                        "requirement_source_node_ids": ["requirement-dynamic-feature-acceptance"],
                    },
                }
            ],
        },
        context=PatchCommandContext(
            run_id=run_id,
            current_graph_position=started.projection_position,
            actor=Actor(kind=ActorKind.CONTROLLER, id="planner-s-01", role="planner"),
            actor_role="planner",
            proposed_by_node_id="planner-s-01",
        ),
    )
    assert any(event.event_type == "graph_patch_accepted" for event in patched.events)
    return controller


@pytest.mark.asyncio
async def test_dispatch_invalid_worker_contract_is_terminal_not_retryable_infrastructure(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "invalid-execution-contract.db")
    await init_db(engine)
    sessions: async_sessionmaker[AsyncSession] = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    repo = tmp_path / "repo-invalid-contract"
    _init_repo(repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "dispatch-invalid-execution-contract"
    agent = ContractGateAgent("readme")
    try:
        async with sessions() as session:
            session.add(
                RunModel(
                    id=run_id,
                    repo_name="invalid-contract-repo",
                    status=RunStatus.ACTIVE.value,
                    source_branch="main",
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
            worker_payload = {
                "node_id": "worker-legacy-invalid",
                "kind": "worker",
                "role": "builder",
                "state": "planned",
                "objective": "Implement the requested change.",
                "acceptance": ["requested behavior passes"],
                "access_mode": "write",
            }
            events = [
                EventEnvelope(
                    event_id="lifecycle-active",
                    run_id=run_id,
                    position=-1,
                    event_type="run_lifecycle_changed",
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    timestamp=clock.now(),
                    payload=canonical_event_payload(
                        "run_lifecycle_changed", {"to_state": "active"}
                    ),
                ),
                EventEnvelope(
                    event_id="legacy-worker",
                    run_id=run_id,
                    position=-1,
                    event_type="node_created",
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    timestamp=clock.now(),
                    payload=canonical_event_payload(
                        "node_created",
                        worker_payload,
                    ),
                ),
            ]
            await GraphEventStore(session).append_events(run_id, 0, events)
            await session.commit()
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts-invalid-contract"),
        )
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        scheduled = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1, "base_snapshot_id": "baseline"},
        )
        assert any(event.event_type == "agent_dispatch_requested" for event in scheduled.events)
        await dispatcher.dispatch_pending()
        await executor.wait_for_all()

        events = await _read_events(sessions, run_id)
        failures = [
            event.payload
            for event in events
            if event.event_type == "output_record_accepted"
            and event.payload.get("record_type") == "failure_record"
        ]
        assert len(failures) == 1
        assert failures[0]["value"]["failure_class"] == "invalid_plan_failure"
        assert failures[0]["value"]["error_class"] == "invalid_execution_contract"
        assert failures[0]["value"]["retryable"] is False
        assert not any(
            event.event_type == "runtime_retry_scheduled"
            or event.payload.get("record_type") == "recovery_plan"
            for event in events
        )
        projection = await controller.read_projection(run_id)
        assert node_states_view(projection)["worker-legacy-invalid"] == "failed"
        assert all(lease.state != "active" for lease in leases_view(projection).values())
        assert (repo / "README.md").read_text(encoding="utf-8") != "candidate\n"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_prelaunch_reliable_assignment_error_is_durable_invalid_plan_failure(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "prelaunch-assignment-contract.db")
    await init_db(engine)
    sessions: async_sessionmaker[AsyncSession] = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    repo = tmp_path / "repo-prelaunch-assignment"
    _init_repo(repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "prelaunch-assignment-contract"
    assignment = {
        "runner_type": "codex_server",
        "model": "gpt-5.6-luna",
        "profile": "coder",
    }
    carrier = reliable_plan_assignment_carrier(
        skeleton_id="reliable-plan-fff4f6b7-v1",
        selected_runner_type="codex_server",
        arm={
            "arm_id": "luna-work-sol-verification",
            "planner": {**assignment, "model": "gpt-5.6-sol", "profile": "architect"},
            "discovery_worker": {**assignment, "profile": "summarizer"},
            "implementation_worker": assignment,
            "correction_worker": assignment,
            "verifier": {**assignment, "model": "gpt-5.6-sol"},
            "successor_planner": {**assignment, "profile": "architect"},
        },
    )
    expected_reason = (
        "reliable-plan execution is missing sealed assignment carrier; "
        "recreate the run with a qualified assignment arm"
    )
    try:
        async with sessions() as session:
            session.add(
                RunModel(
                    id=run_id,
                    repo_name="prelaunch-assignment-repo",
                    status=RunStatus.ACTIVE.value,
                    source_branch="main",
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
            events = [
                EventEnvelope(
                    event_id="lifecycle-active",
                    run_id=run_id,
                    position=-1,
                    event_type="run_lifecycle_changed",
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    timestamp=clock.now(),
                    payload=canonical_event_payload(
                        "run_lifecycle_changed",
                        {"to_state": "active"},
                    ),
                ),
                EventEnvelope(
                    event_id="reliable-root",
                    run_id=run_id,
                    position=-1,
                    event_type="node_created",
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    timestamp=clock.now(),
                    payload=canonical_event_payload(
                        "node_created",
                        {
                            "node_id": "root",
                            "kind": "root",
                            "role": "run_root",
                            "state": "completed",
                            "reliable_plan_skeleton_id": carrier.skeleton_id,
                            "reliable_plan_assignment_carrier": carrier.model_dump(mode="json"),
                        },
                    ),
                ),
                EventEnvelope(
                    event_id="unstamped-worker",
                    run_id=run_id,
                    position=-1,
                    event_type="node_created",
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    timestamp=clock.now(),
                    payload=canonical_event_payload(
                        "node_created",
                        {
                            "node_id": "worker-missing-assignment",
                            "kind": "worker",
                            "role": "builder",
                            "state": "planned",
                            "objective": "Implement the bounded batch.",
                            "acceptance": ["bounded batch passes"],
                            "access_mode": "write",
                            "effect_contract": "effectful_write",
                            "reliable_plan_skeleton_id": carrier.skeleton_id,
                        },
                    ),
                ),
            ]
            await GraphEventStore(session).append_events(run_id, 0, events)
            await session.commit()

        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts-prelaunch-assignment"),
        )
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        scheduled = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1, "base_snapshot_id": "baseline"},
        )
        assert any(event.event_type == "agent_dispatch_requested" for event in scheduled.events)

        await dispatcher.dispatch_pending(run_id=run_id)

        durable_events = await _read_events(sessions, run_id)
        failures = [
            event.payload["value"]
            for event in durable_events
            if event.event_type == "output_record_accepted"
            and event.payload.get("record_type") == "failure_record"
        ]
        assert failures == [
            {
                "failed_node_id": "worker-missing-assignment",
                "phase": "dispatch",
                "failure_class": "invalid_plan_failure",
                "error_class": "invalid_execution_contract",
                "retryable": False,
                "lease_id": scheduled.events[-2].payload["lease_id"],
                "execution_id": scheduled.events[-2].payload["execution_id"],
                "lease_generation": 1,
                "reason": expected_reason,
            }
        ]
        assert not any(
            event.payload.get("reason") == "runtime_execution_missing_no_callback"
            for event in durable_events
        )
        projection = await controller.read_projection(run_id)
        assert node_states_view(projection)["worker-missing-assignment"] == "failed"
        assert all(lease.state != "active" for lease in leases_view(projection).values())
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_planner_tool_preflight_error_is_durable_invalid_plan_failure(
    tmp_path: Path,
) -> None:
    class MissingSuccessorToolCatalog:
        def preflight(
            self,
            context: ExecutionContext,
            *,
            graph_mcp_available: bool,
        ) -> None:
            del context, graph_mcp_available
            raise ReliablePlanToolPreflightError(missing_tools=("create_successor_planner",))

    engine = create_engine(tmp_path / "planner-tool-preflight-contract.db")
    await init_db(engine)
    sessions: async_sessionmaker[AsyncSession] = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    repo = tmp_path / "repo-planner-tool-preflight"
    _init_repo(repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "planner-tool-preflight-contract"
    assignment = {
        "runner_type": "codex_server",
        "model": "gpt-5.6-luna",
        "profile": "coder",
    }
    carrier = reliable_plan_assignment_carrier(
        skeleton_id="reliable-plan-fff4f6b7-v1",
        selected_runner_type="codex_server",
        arm={
            "arm_id": "luna-work-sol-verification",
            "planner": {**assignment, "model": "gpt-5.6-sol", "profile": "architect"},
            "discovery_worker": {**assignment, "profile": "summarizer"},
            "implementation_worker": assignment,
            "correction_worker": assignment,
            "verifier": {**assignment, "model": "gpt-5.6-sol"},
            "successor_planner": {**assignment, "profile": "architect"},
        },
    )
    expected_reason = (
        "Agent runner 'reliable_plan' configuration error: planner tool preflight failed; "
        "missing tools: create_successor_planner"
    )
    try:
        async with sessions() as session:
            session.add(
                RunModel(
                    id=run_id,
                    repo_name="planner-tool-preflight-repo",
                    status=RunStatus.ACTIVE.value,
                    source_branch="main",
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
            carrier_payload = carrier.model_dump(mode="json")
            events = [
                EventEnvelope(
                    event_id="lifecycle-active",
                    run_id=run_id,
                    position=-1,
                    event_type="run_lifecycle_changed",
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    timestamp=clock.now(),
                    payload=canonical_event_payload(
                        "run_lifecycle_changed",
                        {"to_state": "active"},
                    ),
                ),
                EventEnvelope(
                    event_id="reliable-root",
                    run_id=run_id,
                    position=-1,
                    event_type="node_created",
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    timestamp=clock.now(),
                    payload=canonical_event_payload(
                        "node_created",
                        {
                            "node_id": "root",
                            "kind": "root",
                            "role": "run_root",
                            "state": "completed",
                            "reliable_plan_skeleton_id": carrier.skeleton_id,
                            "reliable_plan_assignment_carrier": carrier_payload,
                        },
                    ),
                ),
                EventEnvelope(
                    event_id="reliable-planner",
                    run_id=run_id,
                    position=-1,
                    event_type="node_created",
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    timestamp=clock.now(),
                    payload=canonical_event_payload(
                        "node_created",
                        {
                            "node_id": "planner-preflight",
                            "kind": "planner",
                            "role": "planner",
                            "state": "planned",
                            "reliable_plan_skeleton_id": carrier.skeleton_id,
                            "reliable_plan_assignment_carrier": carrier_payload,
                            "reliable_plan_assignment_role": "planner",
                            "reliable_plan_selected_runner_type": "codex_server",
                            "runner_model_override": "gpt-5.6-sol",
                            "profile": "architect",
                        },
                    ),
                ),
            ]
            await GraphEventStore(session).append_events(run_id, 0, events)
            await session.commit()

        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            StaticGraphAgentFactory(
                AgentRunnerType.CODEX_SERVER,
                graph_tool_catalog=MissingSuccessorToolCatalog(),
            ),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts-tool-preflight"),
        )
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        scheduled = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1, "base_snapshot_id": "baseline"},
        )
        assert any(event.event_type == "agent_dispatch_requested" for event in scheduled.events)

        completed = await dispatcher.dispatch_pending(run_id=run_id)

        assert len(completed) == 1
        assert completed[0].status == "completed"
        assert completed[0].attempts == 1
        assert completed[0].last_error is None
        durable_events = await _read_events(sessions, run_id)
        failures = [
            event.payload["value"]
            for event in durable_events
            if event.event_type == "output_record_accepted"
            and event.payload.get("record_type") == "failure_record"
        ]
        assert len(failures) == 1
        assert failures[0]["failed_node_id"] == "planner-preflight"
        assert failures[0]["failure_class"] == "invalid_plan_failure"
        assert failures[0]["error_class"] == "invalid_execution_contract"
        assert failures[0]["retryable"] is False
        assert failures[0]["reason"] == expected_reason
        assert not any(
            event.payload.get("reason") == "runtime_execution_missing_no_callback"
            for event in durable_events
        )
        projection = await controller.read_projection(run_id)
        assert node_states_view(projection)["planner-preflight"] == "failed"
        assert all(lease.state != "active" for lease in leases_view(projection).values())
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.timeout(90)
@pytest.mark.graph_qualification
@pytest.mark.skipif(sys.platform != "darwin", reason="dependency reuse is macOS-specific")
async def test_reused_gate_dependencies_run_isolated_python_against_exact_snapshot(
    tmp_path: Path,
) -> None:
    """A reused dependency environment must not import the server's source."""
    repo = tmp_path / "matching-project"
    _init_repo(repo)
    active_project = Path(sys.prefix).resolve().parent
    if not (active_project / "pyproject.toml").is_file():
        # The suite itself is already running inside a gate's disposable venv.
        # Check its isolated interpreter instead of nesting a fallback gate.
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import pathlib, orchestrator; "
                "assert pathlib.Path(orchestrator.__file__).resolve().is_relative_to(pathlib.Path.cwd().resolve())",
            ],
            check=True,
            capture_output=True,
        )
        return
    for filename in ("pyproject.toml", "uv.lock"):
        shutil.copy2(active_project / filename, repo / filename)
    package = repo / "src" / "orchestrator"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text('VERSION = "snapshot"\n', encoding="utf-8")
    (repo / "test_gate_probe.py").write_text(
        "import os, pathlib, sys\n"
        "import orchestrator\n"
        "def test_snapshot():\n"
        "    assert pathlib.Path(orchestrator.__file__).resolve().is_relative_to(pathlib.Path.cwd().resolve())\n"
        "    assert pathlib.Path(sys.prefix).resolve() == pathlib.Path(os.environ['VIRTUAL_ENV']).resolve()\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "snapshot",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()
    probe = (
        "import pathlib, orchestrator; "
        "assert pathlib.Path(orchestrator.__file__).resolve().is_relative_to(pathlib.Path.cwd().resolve()); "
        "assert orchestrator.VERSION == 'snapshot'"
    )
    command = (
        f"uv run python -I -c {shlex.quote(probe)} && "
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 uv run pytest -o addopts= -q test_gate_probe.py"
    )
    report = await enforce_submission_quality_gate(
        run_id="reuse-run",
        node_id="reuse-node",
        execution_id="reuse-execution",
        lease_id="reuse-lease",
        lease_generation=1,
        base_snapshot_id="reuse-base",
        base_tree_sha=tree,
        node_payload={"acceptance_commands": [command]},
        dynamic_feature=None,
        worktree_path=repo,
        candidate_tree_sha=tree,
        snapshot_commit_sha=commit,
        resolved_commands=(
            SubmissionGateCommand(
                command=command, source="node_acceptance_commands", timeout_seconds=60
            ),
        ),
    )
    assert report.status == "passed"


@pytest.mark.asyncio
@pytest.mark.timeout(90)
async def test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout(
    tmp_path: Path,
) -> None:
    """A uv check uses an exact detached snapshot of a disposable repository."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    package = repo / "src" / "isolation_probe"
    package.mkdir(parents=True)
    source = package / "__init__.py"
    source.write_text("VERSION = 'committed'\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "isolation-probe"\nversion = "0.0.0"\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "src", "pyproject.toml"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "probe",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    tree = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    source.write_text("VERSION = 'uncommitted'\n", encoding="utf-8")
    probe = (
        "import isolation_probe, pathlib, sys; "
        "source = pathlib.Path(isolation_probe.__file__); "
        "print(source); print(sys.prefix); print(isolation_probe.VERSION)"
    )
    command = f"uv run python -c {shlex.quote(probe)}"
    report = await enforce_submission_quality_gate(
        run_id="uv-hermetic-run",
        node_id="uv-hermetic-node",
        execution_id="uv-hermetic-execution",
        lease_id="uv-hermetic-lease",
        lease_generation=1,
        base_snapshot_id="uv-hermetic-base",
        base_tree_sha=tree,
        node_payload={
            "acceptance_commands": [command],
            "acceptance_command_timeout_seconds": 15,
        },
        dynamic_feature=None,
        worktree_path=repo,
        candidate_tree_sha=tree,
        snapshot_commit_sha=commit,
        resolved_commands=(
            SubmissionGateCommand(
                command=command,
                source="node_acceptance_commands",
                timeout_seconds=15,
            ),
        ),
    )

    imported_path_text, environment_path_text, version = report.results[0].stdout_tail.splitlines()
    imported_path = Path(imported_path_text)
    environment_path = Path(environment_path_text)
    assert report.status == "passed"
    assert imported_path.name == "__init__.py"
    assert "orchestrator-submission-gate-" in str(imported_path)
    assert imported_path.exists() is False
    assert "orchestrator-submission-gate-" in str(environment_path)
    assert "runtime/venv" in str(environment_path)
    assert environment_path.exists() is False
    assert version == "committed"
    assert source.read_text(encoding="utf-8") == "VERSION = 'uncommitted'\n"


class CorrectingGateAgent:
    """Uses actionable callback failure to correct and resubmit in one turn."""

    def __init__(self) -> None:
        self.first_rejection: str | None = None
        self.prompt = ""
        self._active_execution_id: str | None = None
        self._close_request_id: str | None = None

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="correcting-gate-agent",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="scripted gate agent writes only during its awaited execute call",
            ),
        )

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: ChecklistUpdateCallback,
        on_submit: SubmitCallback,
        on_output: LogLineCallback | None = None,
        on_grade: GradeCallback | None = None,
        on_agent_metadata: AgentMetadataCallback | None = None,
        on_escalation: EscalationCallback | None = None,
    ) -> ExecutionResult:
        del on_checklist_update, on_output, on_grade, on_agent_metadata, on_escalation
        self._active_execution_id = context.execution_id
        self.prompt = context.prompt
        try:
            await on_submit()
        except ValueError as exc:
            self.first_rejection = str(exc)
        else:
            raise AssertionError("submission unexpectedly passed its failing gate")
        Path(context.working_dir, "README.md").write_text("ready\n", encoding="utf-8")
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        if request.execution_id != self._active_execution_id:
            raise ValueError("close request does not match this correcting gate execution")
        if (
            self._close_request_id is not None
            and self._close_request_id != request.close_request_id
        ):
            raise ValueError("conflicting correcting gate close request")
        self._close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"correcting-gate:{request.execution_id}",
            disposition="stop_sent",
        )

    async def cancel(self) -> None:
        return None


class ContractGateAgent:
    """Mutates a real worktree and records a typed gate rejection, if any."""

    def __init__(self, mutation: str) -> None:
        self._mutation = mutation
        self.rejection: str | None = None
        self.execute_count = 0
        self._active_execution_id: str | None = None
        self._close_request_id: str | None = None

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="contract-gate-agent",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="scripted gate agent writes only during its awaited execute call",
            ),
        )

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: ChecklistUpdateCallback,
        on_submit: SubmitCallback,
        on_output: LogLineCallback | None = None,
        on_grade: GradeCallback | None = None,
        on_agent_metadata: AgentMetadataCallback | None = None,
        on_escalation: EscalationCallback | None = None,
    ) -> ExecutionResult:
        del on_checklist_update, on_output, on_grade, on_agent_metadata, on_escalation
        self.execute_count += 1
        self._active_execution_id = context.execution_id
        worktree = Path(context.working_dir)
        if self._mutation == "readme":
            (worktree / "README.md").write_text("candidate\n", encoding="utf-8")
        elif self._mutation == "new_failure":
            (worktree / "new-failure").write_text("present\n", encoding="utf-8")
        else:
            raise AssertionError(f"unknown gate test mutation {self._mutation!r}")
        try:
            await on_submit()
        except ValueError as exc:
            self.rejection = str(exc)
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        if request.execution_id != self._active_execution_id:
            raise ValueError("close request does not match this gate execution")
        if (
            self._close_request_id is not None
            and self._close_request_id != request.close_request_id
        ):
            raise ValueError("conflicting gate close request")
        self._close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"gate:{request.execution_id}",
            disposition="stop_sent",
        )

    async def cancel(self) -> None:
        return None


@pytest.mark.asyncio
async def test_dispatch_rejects_incomplete_incident_plan_verifier_before_runner_execute(
    tmp_path: Path,
) -> None:
    fixture_path = Path(__file__).parents[1] / "fixtures/graph/ca8faa94_plan_verifier.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    node_payload = dict(fixture["node"])
    node_payload.pop("objective")
    # Cache authority belongs to the incident's routine snapshot.  This focused
    # dispatch graph has no snapshot record; omit only that unrelated carrier so
    # execution reaches the verifier-contract preflight under test.
    node_payload.pop("cache_authority_hash")
    requirement = fixture["requirement"]
    artifact = fixture["artifact"]

    engine = create_engine(tmp_path / "invalid-plan-verifier-contract.db")
    await init_db(engine)
    sessions: async_sessionmaker[AsyncSession] = create_session_factory(engine)
    async with sessions() as agent_session:
        await seed_default_agents(agent_session)
    repo = tmp_path / "repo-invalid-plan-verifier-contract"
    _init_repo(repo)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "dispatch-invalid-plan-verifier-contract"
    runner = ContractGateAgent("readme")
    try:
        async with sessions() as session:
            session.add(
                RunModel(
                    id=run_id,
                    repo_name="invalid-plan-verifier-contract-repo",
                    status=RunStatus.ACTIVE.value,
                    source_branch="main",
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
            raw_events = [
                (
                    "run_lifecycle_changed",
                    {"to_state": "active"},
                ),
                (
                    "node_created",
                    {
                        "node_id": "requirement-dynamic-feature-acceptance",
                        "kind": "requirement",
                        "state": "completed",
                    },
                ),
                (
                    "output_record_accepted",
                    requirement,
                ),
                (
                    "node_created",
                    {
                        "node_id": "worker-discovery-description-first",
                        "kind": "worker",
                        "role": "discovery",
                        "state": "completed",
                        "access_mode": "read_only",
                        "effect_contract": "read_only_semantic",
                        "semantic_stage": "discovery",
                    },
                ),
                (
                    "output_record_accepted",
                    artifact,
                ),
                (
                    "node_created",
                    node_payload,
                ),
                (
                    "edge_created",
                    {
                        "edge_id": (
                            "edge-requirement-dynamic-feature-acceptance-requirement-to-"
                            "verifier-plan-description-first"
                        ),
                        "from_node_id": "requirement-dynamic-feature-acceptance",
                        "from_port": "requirement",
                        "to_node_id": "verifier-plan-description-first",
                        "to_port": "requirement_1",
                        "required": True,
                        "accepted_record_selector": {
                            "record_type": "requirement_record",
                        },
                    },
                ),
                (
                    "edge_created",
                    {
                        "edge_id": (
                            "edge-worker-discovery-description-first-semantic-plan-to-"
                            "verifier-plan-description-first"
                        ),
                        "from_node_id": "worker-discovery-description-first",
                        "from_port": "semantic_artifact",
                        "to_node_id": "verifier-plan-description-first",
                        "to_port": "semantic_artifact",
                        "required": True,
                        "accepted_record_selector": {
                            "record_type": "semantic_artifact",
                            "schema": "SemanticArtifact",
                            "semantic_schema_id": "reliable-plan-implementation-plan",
                            "semantic_schema_version": 1,
                            "authority_status": "accepted",
                        },
                    },
                ),
                (
                    "input_bound",
                    {
                        "edge_id": (
                            "edge-requirement-dynamic-feature-acceptance-requirement-to-"
                            "verifier-plan-description-first"
                        ),
                        "to_node_id": "verifier-plan-description-first",
                        "to_port": "requirement_1",
                        "record_ids": ["requirement-dynamic-feature-acceptance"],
                    },
                ),
                (
                    "input_bound",
                    {
                        "edge_id": (
                            "edge-worker-discovery-description-first-semantic-plan-to-"
                            "verifier-plan-description-first"
                        ),
                        "to_node_id": "verifier-plan-description-first",
                        "to_port": "semantic_artifact",
                        "record_ids": [
                            "semantic-artifact-exec-34522d387f504b62a3c18e8c8fa33ac8-"
                            "semantic_artifact"
                        ],
                    },
                ),
            ]
            events = [
                EventEnvelope(
                    event_id=f"incident-{index}",
                    run_id=run_id,
                    position=-1,
                    event_type=event_type,
                    schema_version=1,
                    actor=Actor(kind=ActorKind.CONTROLLER),
                    timestamp=clock.now(),
                    payload=canonical_event_payload(event_type, payload),
                )
                for index, (event_type, payload) in enumerate(raw_events)
            ]
            await GraphEventStore(session).append_events(run_id, 0, events)
            await session.commit()

        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"verifier": runner}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(
                tmp_path / "artifacts-invalid-plan-verifier-contract"
            ),
        )
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        scheduled = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1, "base_snapshot_id": "baseline"},
        )
        assert any(event.event_type == "agent_dispatch_requested" for event in scheduled.events)

        await dispatcher.dispatch_pending()
        await executor.wait_for_all()

        assert runner.execute_count == 0
        events = await _read_events(sessions, run_id)
        failures = [
            event.payload
            for event in events
            if event.event_type == "output_record_accepted"
            and event.payload.get("record_type") == "failure_record"
        ]
        assert len(failures) == 1
        assert failures[0]["value"]["failure_class"] == "invalid_plan_failure"
        assert failures[0]["value"]["error_class"] == "invalid_execution_contract"
        assert failures[0]["value"]["retryable"] is False
        assert "missing or empty fields: objective" in failures[0]["value"]["reason"]
        assert not any(
            event.event_type == "runtime_retry_scheduled"
            or event.payload.get("record_type") == "recovery_plan"
            or event.payload.get("reason") == "runner_died"
            for event in events
        )
        projection = await controller.read_projection(run_id)
        assert node_states_view(projection)["verifier-plan-description-first"] == "failed"
        assert all(lease.state != "active" for lease in leases_view(projection).values())
        assert (repo / "README.md").read_text(encoding="utf-8") != "candidate\n"
    finally:
        await engine.dispose()


class HostileReadOnlySemanticAgent:
    """Attempts residue in its runner cwd, then submits a typed semantic artifact."""

    def __init__(self, *, block: bool = False) -> None:
        self.block = block
        self.started = asyncio.Event()
        self.working_dir: Path | None = None
        self._active_execution_id: str | None = None
        self._close_request_id: str | None = None

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="hostile-read-only-semantic-agent",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="scripted semantic agent writes only during its awaited execute call",
            ),
        )

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: ChecklistUpdateCallback,
        on_submit: SubmitCallback,
        on_output: LogLineCallback | None = None,
        on_grade: GradeCallback | None = None,
        on_agent_metadata: AgentMetadataCallback | None = None,
        on_escalation: EscalationCallback | None = None,
    ) -> ExecutionResult:
        del on_checklist_update, on_output, on_grade, on_agent_metadata, on_escalation
        self._active_execution_id = context.execution_id
        self.working_dir = Path(context.working_dir)
        assert self.working_dir.name == "snapshot"
        assert "orchestrator-submission-gate-" in str(self.working_dir)
        (self.working_dir / "README.md").write_text("hostile runner mutation\n")
        (self.working_dir / ".ignored-read-only-residue").write_text("residue\n")
        self.started.set()
        if self.block:
            await asyncio.Event().wait()
        await on_submit(
            {
                "outputs": {
                    "semantic_artifact": {
                        "summary": "Read-only discovery result",
                        "batches": [
                            {
                                "batch_id": "batch-1",
                                "objective": "Implement the requested feature",
                                "acceptance": ["downstream checks pass"],
                            }
                        ],
                    }
                }
            }
        )
        return ExecutionResult(
            success=True,
            completion_cause=(
                "terminal_answer_completed" if self._close_request_id is not None else None
            ),
            completion_close_request_id=self._close_request_id,
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        if request.execution_id != self._active_execution_id:
            raise ValueError("close request does not match this read-only execution")
        if (
            self._close_request_id is not None
            and self._close_request_id != request.close_request_id
        ):
            raise ValueError("conflicting read-only close request")
        self._close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"read-only:{request.execution_id}",
            disposition="stop_sent",
        )

    async def cancel(self) -> None:
        return None


def _submission_gate_routine(
    command: str,
    accepted_fingerprints: list[str],
) -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "submission-gate-contract",
            "name": "Submission gate contract",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Task 1",
                            "accepted_baseline_failure_fingerprints": (accepted_fingerprints),
                            "auto_verify": {
                                "items": [
                                    {
                                        "id": "required-gate",
                                        "cmd": command,
                                        "must": True,
                                    }
                                ]
                            },
                        }
                    ],
                }
            ],
        }
    )


@pytest.mark.asyncio
async def test_gate_rejects_before_stage_then_persists_exact_witness_after_correction(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "submission-gate.db")
    await init_db(engine)
    session_factory: async_sessionmaker[AsyncSession] = create_session_factory(engine)
    async with session_factory() as agent_session:
        await seed_default_agents(agent_session)
    repo = tmp_path / "repo"
    _init_repo(repo)
    config_dir = repo / ".task-world"
    config_dir.mkdir()
    config_path = config_dir / "config.yaml"
    config_path.write_text(
        'test_command: "test -s README.md"\nhost_validation_command: "grep -q ready README.md"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", ".task-world/config.yaml"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "declare submission gate",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "submission-gate-same-session"
    agent = CorrectingGateAgent()

    class ChangingConfigExecutor(GraphDispatchExecutor):
        async def _ensure_submission_gate_baseline(
            self, context: GraphDispatchContext, boundary: Any
        ) -> SubmissionGateBaseline:
            # A checkout edit after the snapshot must leave the captured
            # validation contract intact.
            captured_config = config_path.read_text(encoding="utf-8")
            config_path.write_text("test_command: null\n", encoding="utf-8")
            try:
                return await super()._ensure_submission_gate_baseline(context, boundary)
            finally:
                config_path.write_text(captured_config, encoding="utf-8")

    try:
        controller = await _seed_active_run(session_factory, run_id, clock, ids)
        executor = ChangingConfigExecutor(
            session_factory,
            controller,
            AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        dispatcher = OutboxDispatcher(session_factory, executor, clock)

        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

        assert agent.first_rejection is not None
        assert agent.first_rejection.startswith("submit callback rejected:")
        assert '"disposition":"rejected"' in agent.first_rejection
        assert '"rejection_category":"candidate_check_failed"' in agent.first_rejection
        assert '"exit_code":1' in agent.first_rejection
        assert "grep -q ready README.md" in agent.first_rejection
        events = await _read_events(session_factory, run_id)
        staged = [event for event in events if event.event_type == "runner_submission_staged"]
        assert len(staged) == 1, " | ".join(
            f"{event.event_type}:{event.payload.get('reason')}:{event.payload.get('error_detail')}"
            for event in events[-10:]
        )
        witness = staged[0].payload["validation_witness"]
        assert witness["run_id"] == run_id
        assert witness["node_id"] == "worker-step-1-task-1"
        assert witness["execution_id"] == staged[0].payload["execution_id"]
        assert witness["lease_id"] == staged[0].payload["lease_id"]
        assert witness["lease_generation"] == staged[0].payload["lease_generation"]
        assert witness["base_snapshot_id"] == staged[0].payload["base_snapshot_id"]
        assert witness["disposition"] == "passed"
        assert witness["validated_boundary"] == {
            "snapshot_id": staged[0].payload["staged_snapshot_id"],
            "snapshot_ref": staged[0].payload["staged_snapshot_ref"],
            "commit_sha": staged[0].payload["staged_commit_sha"],
            "tree_sha": staged[0].payload["staged_tree_sha"],
            "boundary_hash": staged[0].payload["boundary_hash"],
        }
        commands = {result["source"]: result for result in witness["commands"]}
        assert commands["project_test_command"]["status"] == "passed"
        command = commands["project_host_validation_command"]
        assert command["timeout_seconds"] == 600
        assert command["status"] == "passed"
        assert command["exit_code"] == 0
        assert command["duration_ms"] >= 0
        assert command["stdout_bytes"] >= 0
        assert command["stderr_bytes"] >= 0
        assert len(command["command_sha256"]) == 64
        assert len(command["stdout_sha256"]) == 64
        assert len(command["stderr_sha256"]) == 64
        assert witness["baseline"]["base_tree_sha"]
        assert witness["baseline"]["status"] == "failed"
        assert "Task World runs this host validation command at submission" in agent.prompt
        assert "grep -q ready README.md" in agent.prompt
        assert "pending" in agent.prompt

        async with session_factory() as session:
            audits = await GraphSubmissionGateAuditRepository(session).list_for_run(
                run_id, limit=20
            )
        assert [audit.phase for audit in audits] == [
            "baseline",
            "submission",
            "submission",
        ]
        assert [audit.status for audit in audits] == ["failed", "failed", "passed"]
        assert audits[0].base_tree_sha == witness["baseline"]["base_tree_sha"]
        assert audits[1].candidate_tree_sha is not None
        assert audits[1].failure_fingerprint is None
        assert audits[1].report["results"][0]["failure_identity_status"] == "unknown"
        assert audits[2].candidate_tree_sha == witness["validated_boundary"]["tree_sha"]

        projection = await controller.read_projection(run_id)
        attempt = execution_attempts_view(projection)[staged[0].payload["execution_id"]]
        assert attempt.validation_witness is not None
        # Only the corrected submission staged/finalized. The rejected callback
        # neither consumed its lease nor created a competing execution.
        assert len(leases_view(projection)) == 1
        assert node_states_view(projection)["worker-step-1-task-1"] == "completed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_gate_deadline_checkpoints_exact_candidate_without_charging_a_model_repair(
    tmp_path: Path,
) -> None:
    class DeadlineGateAgent(SubmitAgent):
        acknowledgement: SubmissionAcknowledgement | None = None

        async def execute(
            self,
            context: ExecutionContext,
            on_checklist_update: ChecklistUpdateCallback,
            on_submit: SubmitCallback,
            on_output: LogLineCallback | None = None,
            on_grade: GradeCallback | None = None,
            on_agent_metadata: AgentMetadataCallback | None = None,
            on_escalation: EscalationCallback | None = None,
        ) -> ExecutionResult:
            self._bind_execution(context)
            (Path(context.working_dir) / "README.md").write_text("candidate\n", encoding="utf-8")
            try:
                await on_submit(
                    SubmissionInvocation(
                        execution_id=context.execution_id,
                        answer_attempt_id="deadline-answer",
                        transport_channel="scripted_runner",
                        transport_session_id="deadline-session",
                        transport_request_id="deadline-request",
                        arguments=None,
                    )
                )
            except SubmissionRejectedError as exc:
                self.acknowledgement = exc.acknowledgement
                raise
            raise AssertionError("incomplete validation unexpectedly accepted the candidate")

    engine = create_engine(tmp_path / "submission-deadline.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as session:
        await seed_default_agents(session)
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / ".task-world").mkdir()
    command = (
        "if grep -qx candidate README.md; then printf 'checking candidate\\n'; exec sleep 30; fi"
    )
    _commit_file(
        repo,
        ".task-world/config.yaml",
        json.dumps({"test_command": command, "test_command_timeout_seconds": 1}),
        "declare a validation deadline",
    )
    run_id = "submission-deadline"
    clock = FixedClock()
    agent = DeadlineGateAgent()
    try:
        controller = await _seed_active_run(
            sessions, run_id, clock, SequentialIds(), task_units=True
        )
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"worker": agent}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

        acknowledgement = agent.acknowledgement
        assert acknowledgement is not None
        assert acknowledgement.disposition == "rejected"
        assert acknowledgement.rejection_category == "validation_environment_blocked"
        assert acknowledgement.failure_diagnostic is not None
        assert acknowledgement.failure_diagnostic.category == "infrastructure_environment"
        assert acknowledgement.failure_diagnostic.correction_allowed is False
        assert acknowledgement.failure_diagnostic.next_action == "resolve_environment"
        evidence = acknowledgement.rejection_evidence
        assert evidence is not None
        assert evidence.timed_out is True
        assert evidence.exit_code is None
        assert evidence.semantic_failure_fingerprint is None
        assert "timed out at the configured 1-second deadline" in evidence.final_diagnostic
        assert "operator review" in evidence.final_diagnostic
        assert "checking candidate" in evidence.final_diagnostic

        events = await _read_events(sessions, run_id)
        assert not any(
            event.event_type in {"decision_answer_rejected", "runner_submission_staged"}
            for event in events
        )
        (checkpoint,) = [
            event for event in events if event.event_type == "task_builder_checkpointed"
        ]
        assert checkpoint.payload["reason"] == "validation_blocked"
        assert checkpoint.payload["paused"] is True
        saved_candidate = subprocess.check_output(
            ["git", "show", f"{checkpoint.payload['commit_sha']}:README.md"],
            cwd=repo,
            text=True,
        )
        assert saved_candidate == "candidate\n"

        async with sessions() as session:
            baseline, submission = await GraphSubmissionGateAuditRepository(session).list_for_run(
                run_id, limit=20
            )
        assert baseline.status == "passed"
        assert submission.phase == "submission"
        assert submission.status == "failed"
        assert submission.report["results"][0]["status"] == "timeout"
        assert submission.candidate_tree_sha == checkpoint.payload["tree_sha"]
        assert evidence.durable_audit_reference == f"graph-event:{run_id}:{submission.id}"

        projection = await controller.read_projection(run_id)
        assert node_states_view(projection)[checkpoint.payload["node_id"]] == "suspended"
        assert all(lease.state != "active" for lease in leases_view(projection).values())
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_passing_noisy_gate_stages_exact_candidate_with_audit_provenance(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "noisy-submission-gate.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as session:
        await seed_default_agents(session)
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / ".task-world").mkdir()
    noisy = """awk 'BEGIN { for (i=0; i<2500; i++) print "é" }'"""
    host_command = f"test -s README.md && {noisy}"
    project_command = f"{noisy} # {'é' * 4_000}"
    _commit_file(
        repo,
        ".task-world/config.yaml",
        json.dumps({"host_validation_command": host_command, "test_command": project_command}),
        "declare noisy validation",
    )
    run_id = "noisy-submission-gate"
    clock = FixedClock()
    agent = ContractGateAgent("readme")
    try:
        controller = await _seed_active_run(sessions, run_id, clock, SequentialIds())
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

        async with sessions() as session:
            baseline, submission = await GraphSubmissionGateAuditRepository(session).list_for_run(
                run_id, limit=20
            )
        assert baseline.status == submission.status == "passed"
        commands = {
            "project_host_validation_command": host_command,
            "project_test_command": project_command,
        }
        for audit in (baseline, submission):
            outcomes = {result["source"]: result for result in audit.report["results"]}
            assert outcomes.keys() == commands.keys()
            for source, command in commands.items():
                assert outcomes[source]["command"] == command
                assert outcomes[source]["stdout_tail"] == "é\n" * 2500
        events = await _read_events(sessions, run_id)
        staged = [event for event in events if event.event_type == "runner_submission_staged"]
        assert len(staged) == 1, [
            event.payload.get("error_detail")
            for event in events
            if event.event_type == "runner_recovery_requested"
        ]
        event = staged[0]
        witness = event.payload["validation_witness"]
        assert witness["durable_audit_reference"] == f"graph-event:{run_id}:{submission.id}"
        assert witness["validated_boundary"]["tree_sha"] == submission.candidate_tree_sha
        assert witness["validated_boundary"]["snapshot_id"] == event.payload["staged_snapshot_id"]
        assert witness["baseline"]["base_tree_sha"] == baseline.base_tree_sha
        assert witness["baseline"]["status"] == "passed"
        compact = {result["source"]: result for result in witness["commands"]}
        assert compact["project_host_validation_command"]["command"] == host_command
        assert compact["project_test_command"]["command_truncated"] is True
        for result in submission.report["results"]:
            summary = compact[result["source"]]
            for field in ("status", "command_sha256", "stdout_sha256", "stdout_bytes"):
                assert summary[field] == result[field]
        projection = await controller.read_projection(run_id)
        attempt = execution_attempts_view(projection)[event.payload["execution_id"]]
        assert attempt.completion_disposition == "finalized_accepted"
        assert not any(event.event_type == "runner_recovery_requested" for event in events)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compiled_gate_contract_survives_seed_and_controls_full_dispatch(
    tmp_path: Path,
) -> None:
    scenario = "unchanged_explicit"
    mutation = "readme"
    baseline_status = "failed"
    accepted = True
    expected_disposition = "baseline_exempted"
    """Use the real seed/controller/dispatcher/Git/CAS path for gate authority."""
    engine = create_engine(tmp_path / f"{scenario}.db")
    await init_db(engine)
    session_factory: async_sessionmaker[AsyncSession] = create_session_factory(engine)
    async with session_factory() as agent_session:
        await seed_default_agents(agent_session)
    repo = tmp_path / f"repo-{scenario}"
    _init_repo(repo)
    marker = tmp_path / f"{scenario}-gate-executions"
    marker_arg = shlex.quote(str(marker))
    if scenario in {"unchanged_explicit", "unchanged_missing"}:
        command = (
            f"printf x >> {marker_arg}; "
            "printf 'FAILED tests/unit/test_known.py::test_red - details\\n' >&2; exit 8"
        )
    elif scenario == "changed_failure":
        command = (
            f"printf x >> {marker_arg}; "
            "if grep -q candidate README.md; then "
            "printf 'FAILED tests/unit/test_after.py::test_red - details\\n' >&2; "
            "else printf 'FAILED tests/unit/test_before.py::test_red - details\\n' >&2; fi; "
            "exit 8"
        )
    else:
        command = (
            f"printf x >> {marker_arg}; "
            "if test -f new-failure; then "
            "printf 'FAILED tests/unit/test_new.py::test_red - details\\n' >&2; exit 9; fi"
        )

    probe_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    probe_tree = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    probe = await capture_submission_gate_baseline(
        run_id="fingerprint-probe",
        node_id="worker-step-1-task-1",
        execution_id="exec-probe",
        lease_id="lease-probe",
        lease_generation=1,
        base_snapshot_id="snapshot-probe",
        base_tree_sha=probe_tree,
        node_payload={"acceptance_commands": [command]},
        dynamic_feature=None,
        worktree_path=repo,
        snapshot_commit_sha=probe_commit,
    )
    assert probe.status == baseline_status
    declared = (
        list(probe.failure_fingerprints)
        if scenario in {"unchanged_explicit", "changed_failure"}
        else []
    )
    marker.unlink()

    clock = FixedClock()
    ids = SequentialIds()
    run_id = f"full-dispatch-{scenario}"
    agent = ContractGateAgent(mutation)
    artifact_store = FilesystemArtifactStore(tmp_path / f"artifacts-{scenario}")
    try:
        controller = await _seed_active_run(
            session_factory,
            run_id,
            clock,
            ids,
            routine=_submission_gate_routine(command, declared),
        )
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=artifact_store,
        )
        dispatcher = OutboxDispatcher(session_factory, executor, clock)

        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

        events = await _read_events(session_factory, run_id)
        baseline_event = next(
            event for event in events if event.event_type == "runner_baseline_recorded"
        )
        async with session_factory() as session:
            repository = GraphSubmissionGateAuditRepository(session)
            original_audits = await repository.list_for_run(run_id, limit=20)
        assert [audit.phase for audit in original_audits] == ["baseline", "submission"]
        assert [audit.status for audit in original_audits] == [
            baseline_status,
            expected_disposition,
        ]
        baseline_audit, submission_audit = original_audits
        assert baseline_audit.base_tree_sha == baseline_event.payload["baseline_tree_sha"]
        assert baseline_audit.report["base_tree_sha"] == baseline_audit.base_tree_sha
        assert baseline_audit.report["results"][0]["command"] == command
        assert baseline_audit.report["results"][0]["source"] == "node_acceptance_commands"
        assert submission_audit.candidate_tree_sha is not None
        assert submission_audit.candidate_tree_sha != submission_audit.base_tree_sha
        assert marker.read_text(encoding="utf-8") == "xx"

        canonical_audits = tuple(
            (
                audit.id,
                audit.phase,
                audit.status,
                audit.base_tree_sha,
                audit.candidate_tree_sha,
                audit.failure_fingerprint,
                audit.report,
            )
            for audit in original_audits
        )
        async with session_factory() as session:
            await session.execute(
                delete(GraphSubmissionGateAuditModel).where(
                    GraphSubmissionGateAuditModel.run_id == run_id
                )
            )
            await session.commit()
        async with session_factory() as session:
            rebuilt = await GraphSubmissionGateAuditRepository(session).list_for_run(
                run_id, limit=20
            )
        assert (
            tuple(
                (
                    audit.id,
                    audit.phase,
                    audit.status,
                    audit.base_tree_sha,
                    audit.candidate_tree_sha,
                    audit.failure_fingerprint,
                    audit.report,
                )
                for audit in rebuilt
            )
            == canonical_audits
        )

        terminal_types = (
            "runner_submission_staged",
            "runner_completion_witnessed",
            "runner_execution_finalized",
            "callback_accepted",
            "lease_released",
        )
        counts = {
            event_type: sum(event.event_type == event_type for event in events)
            for event_type in terminal_types
        }
        if accepted:
            assert agent.rejection is None
            assert counts == {event_type: 1 for event_type in terminal_types}
            ordered = [event.event_type for event in events if event.event_type in terminal_types]
            assert ordered == list(terminal_types)
            staged = next(
                event for event in events if event.event_type == "runner_submission_staged"
            )
            witness = staged.payload["validation_witness"]
            assert witness["disposition"] == "baseline_exempted"
            assert witness["baseline"] == baseline_audit.report
            assert witness["baseline"]["base_tree_sha"] == baseline_audit.base_tree_sha
            assert witness["baseline"]["failure_fingerprints"] == declared
            assert witness["commands"][0]["command"] == command
            assert witness["commands"][0]["status"] == "failed"
            assert witness["commands"][0]["source"] == "node_acceptance_commands"
            assert witness["validated_boundary"] == {
                "snapshot_id": staged.payload["staged_snapshot_id"],
                "snapshot_ref": staged.payload["staged_snapshot_ref"],
                "commit_sha": staged.payload["staged_commit_sha"],
                "tree_sha": staged.payload["staged_tree_sha"],
                "boundary_hash": staged.payload["boundary_hash"],
            }
            assert submission_audit.candidate_tree_sha == staged.payload["staged_tree_sha"]
            assert submission_audit.report["status"] == "baseline_exempted"
            assert (
                submission_audit.report["candidate_tree_sha"] == staged.payload["staged_tree_sha"]
            )
        else:
            assert agent.rejection is not None
            assert '"rejection_category":"candidate_check_failed"' in agent.rejection
            assert counts == {event_type: 0 for event_type in terminal_types}
            failure = submission_audit.report["results"][0]
            assert failure["command"] == command
            assert failure["source"] == "node_acceptance_commands"
            assert failure["status"] == "failed"
            assert submission_audit.failure_fingerprint is not None
            if scenario == "unchanged_missing":
                assert (
                    submission_audit.failure_fingerprint
                    in baseline_audit.report["failure_fingerprints"]
                )
            elif scenario == "changed_failure":
                assert (
                    submission_audit.failure_fingerprint
                    not in baseline_audit.report["failure_fingerprints"]
                )
            else:
                assert baseline_audit.report["failure_fingerprints"] == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_read_only_semantic_runner_uses_disposable_exact_baseline_checkout(
    tmp_path: Path,
) -> None:
    cancelled = False
    engine = create_engine(tmp_path / f"read-only-{cancelled}.db")
    await init_db(engine)
    session_factory: async_sessionmaker[AsyncSession] = create_session_factory(engine)
    async with session_factory() as agent_session:
        await seed_default_agents(agent_session)
    repo = tmp_path / f"repo-read-only-{cancelled}"
    _init_repo(repo)
    (repo / ".gitignore").write_text(".ignored-*\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "ignore runner residue"], cwd=repo, check=True)
    baseline_bytes = (repo / "README.md").read_bytes()
    clock = FixedClock()
    ids = SequentialIds()
    run_id = f"read-only-dispatch-{cancelled}"
    agent = HostileReadOnlySemanticAgent(block=cancelled)
    try:
        controller = await _seed_read_only_discovery(
            session_factory,
            run_id=run_id,
            clock=clock,
            ids=ids,
        )
        async with session_factory() as session:
            session.add(
                RunModel(
                    id=run_id,
                    repo_name=f"repo-{cancelled}",
                    status=RunStatus.ACTIVE.value,
                    source_branch="main",
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
            await session.commit()
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / f"artifacts-{cancelled}"),
        )
        dispatcher = OutboxDispatcher(session_factory, executor, clock)
        scheduled = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {
                "lease_seconds": 60,
                "max_grants": 1,
                "base_snapshot_id": "baseline",
                "priorities": {"worker-discovery": 100},
            },
        )
        assert any(
            event.event_type == "agent_dispatch_requested"
            and event.payload.get("node_id") == "worker-discovery"
            for event in scheduled.events
        ), [
            (event.event_type, event.payload.get("node_id"), event.payload.get("reason"))
            for event in scheduled.events
        ]
        await dispatcher.dispatch_pending()
        await asyncio.wait_for(agent.started.wait(), timeout=5)
        if cancelled:
            executor.cancel_all()
            with pytest.raises(asyncio.CancelledError):
                await executor.wait_for_all()
        else:
            await executor.wait_for_all()

        assert agent.working_dir is not None
        assert agent.working_dir.exists() is False
        assert (repo / "README.md").read_bytes() == baseline_bytes
        assert (repo / ".ignored-read-only-residue").exists() is False
        async with session_factory() as session:
            audits = await GraphSubmissionGateAuditRepository(session).list_for_run(
                run_id, limit=20
            )
        assert audits[0].phase == "baseline"
        assert audits[0].status == "no_configured_commands"
        assert audits[0].report["results"] == []
        if not cancelled:
            assert audits[1].phase == "submission"
            assert audits[1].status == "no_configured_commands"
    finally:
        await engine.dispose()
