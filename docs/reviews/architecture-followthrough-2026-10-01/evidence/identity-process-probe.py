"""Independent interface/runtime qualification; disposable SQLite and Git only."""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

import yaml
from httpx import ASGITransport, AsyncClient

import orchestrator
from orchestrator.api import create_app
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, RoutineConfig
from orchestrator.db import GraphConflictResolutionJobModel, init_db
from orchestrator.graph import FakeClock, ReliablePlanEvaluationConfig, SequentialIdGenerator
from orchestrator.graph_runtime import (
    GraphController, GraphDispatchExecutor, OutboxDispatcher, StaticGraphAgentFactory,
    assemble_graph_dispatch_context, seed_run,
)
from orchestrator.graph_runtime.conflict_resolution import GraphConflictResolutionJobs
from orchestrator.graph_runtime.errors import ProcessQuiescenceError
from orchestrator.graph_runtime.process_ownership import (
    RunnerProcessIdentity, RunnerProcessState, observe_runner_process,
    read_runner_process_identity, signal_exact_runner_process,
)
from orchestrator.runners import AgentNotFoundError, create_agent_runner, seed_default_agents
from tests.integration.git_helpers import _init_repo
from tests.integration.test_reliable_plan_dispatch_packet import (
    InProcessPacketCodexAgent, PacketTransport,
)


async def main() -> None:
    evidence: dict[str, object] = {"source": str(Path(orchestrator.__file__).resolve())}
    assert str(Path.cwd() / "src") in evidence["source"]
    with tempfile.TemporaryDirectory(prefix="architecture-validator-") as temporary:
        root = Path(temporary)
        app = create_app(db_path=root / "probe.db", routine_dirs=[])
        await init_db(app.state.engine)
        sessions = app.state.session_factory
        clock = FakeClock()
        ids = SequentialIdGenerator()

        async def seed_defaults() -> None:
            async with sessions() as session:
                await seed_default_agents(session)

        async def scheduled_context(routine: RoutineConfig, run_id: str):
            await seed_run(sessions, routine, run_id=run_id, clock=clock, id_gen=ids)
            controller = GraphController(sessions, clock, ids, auto_dispatch=False)
            accepted = await controller.handle_command(
                run_id, await controller.current_position(run_id), "accept_run"
            )
            started = await controller.handle_command(run_id, accepted.projection_position, "start")
            scheduled = await controller.handle_command(
                run_id, started.projection_position, "schedule_tick", {"lease_seconds": 60, "max_grants": 1}
            )
            item = next(i for i in scheduled.outbox_items if i.kind == "agent_dispatch")
            context = await assemble_graph_dispatch_context(sessions, item, worktree_path=str(root))
            return controller, item, context

        try:
            await asyncio.gather(*(seed_defaults() for _ in range(8)))
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
                defaults = (await api.get("/api/agents")).json()
                assert {row["id"] for row in defaults} == {
                    "default-planner", "default-builder", "default-verifier"
                }
                renamed = await api.put("/api/agents/default-builder", json={
                    "name": "Renamed factory", "system_prompt": "Factory custom instruction.",
                    "model_profile": "summarizer",
                })
                assert renamed.status_code == 200
                for name in ["Builder", "Builder (default-builder)", "Builder (default-builder-2)"]:
                    response = await api.post("/api/agents", json={
                        "name": name, "system_prompt": "Independent occupant: " + name,
                    })
                    assert response.status_code == 201
                await asyncio.gather(*(seed_defaults() for _ in range(8)))
                retained = (await api.get("/api/agents/default-builder")).json()
                assert retained["name"] == "Renamed factory"
                assert retained["system_prompt"] == "Factory custom instruction."
                assert retained["model_profile"] == "summarizer"
                assert (await api.delete("/api/agents/default-builder")).status_code == 204
                await asyncio.gather(*(seed_defaults() for _ in range(8)))
                restored = (await api.get("/api/agents/default-builder")).json()
                assert restored["name"] == "Builder (default-builder-3)"
                assert len((await api.get("/api/agents")).json()) == 6
                evidence["concurrent_defaults"] = {"concurrent_sessions_per_round": 8, "rounds": 3,
                    "restored_id": restored["id"], "restored_label": restored["name"], "total_agents": 6}

                created = await api.post("/api/agents", json={
                    "name": "Bound original", "system_prompt": "Persist this exact bound prompt.",
                    "model_profile": "architect",
                })
                assert created.status_code == 201
                agent_id = created.json()["id"]
                definition = {"id": "probe", "name": "Probe", "builder_agent": agent_id,
                    "steps": [{"id": "step", "title": "Step", "tasks": [{"id": "task", "title": "Task",
                    "task_context": "Validate bound instructions.", "requirements": [{"id": "r", "desc": "Done"}]}]}]}
                validation = []
                for level in ("routine", "step", "task"):
                    for malformed in ("../escape", "agent/name", " ", "agent\n"):
                        raw = copy.deepcopy(definition)
                        target = raw if level == "routine" else raw["steps"][0] if level == "step" else raw["steps"][0]["tasks"][0]
                        target["builder_agent"] = malformed
                        result = await api.post("/api/routines/validate", json={"yaml_content": yaml.safe_dump(raw)})
                        assert result.status_code == 200 and result.json()["valid"] is False
                        assert "builder_agent" in " ".join(result.json()["errors"])
                        validation.append({"level": level, "malformed": malformed, "rejected": True})
                invalid_profile = await api.post("/api/agents", json={
                    "name": "Invalid profile", "system_prompt": "x", "model_profile": "bad-profile"
                })
                assert invalid_profile.status_code == 422
                evidence["api_validation"] = {"malformed_binding_cases": validation, "invalid_profile_http": 422}

                for runner, mapping in (("codex_server", {"designer": "codex-task", "architect": "codex-agent"}),
                                         ("cli_subprocess", {"designer": "cli-task", "architect": "cli-agent"})):
                    response = await api.put(f"/api/agent-runners/{runner}/model-profile-defaults", json={
                        "agent_runner_type": runner, "model_profile_defaults": mapping})
                    assert response.status_code == 200
                raw_task = copy.deepcopy(definition)
                raw_task["steps"][0]["tasks"][0]["profile"] = "designer"
                saved = root / "routine.yaml"
                saved.write_text(yaml.safe_dump(raw_task))
                controller, task_item, before = await scheduled_context(
                    RoutineConfig.model_validate(yaml.safe_load(saved.read_text())), "task-profile")
                _, agent_item, agent_context = await scheduled_context(RoutineConfig.model_validate(definition), "agent-profile")
                assert before.effective_profile.value == "designer"
                assert agent_context.effective_profile.value == "architect"
                assert (await api.put(f"/api/agents/{agent_id}", json={"name": "Bound renamed"})).status_code == 200
                reused = await api.post("/api/agents", json={"name": "Bound original", "system_prompt": "WRONG PROMPT"})
                assert reused.status_code == 201
                after = await assemble_graph_dispatch_context(sessions, task_item, worktree_path=str(root))
                assert before.agent_system_prompt == after.agent_system_prompt == "Persist this exact bound prompt."
                assert after.node_payload["builder_agent"] == agent_id
                matrix = []

                def check_runner(context, runner, fallback, expected):
                    observed = []
                    def construct(selected, config, *, run_id, phase):
                        observed.append((selected, dict(config)))
                        return create_agent_runner(selected, config, run_id=run_id, phase=phase)
                    factory = StaticGraphAgentFactory(runner, {"model": fallback} if fallback else {}, runner_builder=construct)
                    instance = factory.create_runner(context)
                    assert instance.info.agent_runner_type == runner
                    assert observed == [(runner, {"model": expected} if expected else {})]
                    matrix.append({"task_profile": context.node_payload.get("profile"),
                        "effective_profile": context.effective_profile.value, "runner": runner.value,
                        "fallback": fallback, "actual_model": observed[0][1].get("model")})
                    return factory

                for selected, prefix in ((AgentRunnerType.CODEX_SERVER, "codex"), (AgentRunnerType.CLI_SUBPROCESS, "cli")):
                    factory = check_runner(after, selected, "wrong-fallback", prefix + "-task")
                    check_runner(agent_context, selected, "wrong-fallback", prefix + "-agent")
                executor = GraphDispatchExecutor(sessions, controller, factory, worktree_path=root,
                    artifact_store=FilesystemArtifactStore(root / "artifacts"))
                assert executor._execution_context(after).prompt.startswith("Persist this exact bound prompt.")
                response = await api.put("/api/agent-runners/codex_server/model-profile-defaults", json={
                    "agent_runner_type": "codex_server", "model_profile_defaults": {}})
                assert response.status_code == 200
                fresh = await assemble_graph_dispatch_context(sessions, task_item, worktree_path=str(root))
                check_runner(fresh, AgentRunnerType.CODEX_SERVER, "explicit-fallback", "explicit-fallback")
                check_runner(fresh, AgentRunnerType.CODEX_SERVER, None, None)
                assert (await api.put(f"/api/agents/{agent_id}", json={"model_profile": "summarizer"})).status_code == 200
                refreshed_agent = await assemble_graph_dispatch_context(sessions, agent_item, worktree_path=str(root))
                unchanged_task = await assemble_graph_dispatch_context(sessions, task_item, worktree_path=str(root))
                assert refreshed_agent.effective_profile.value == "summarizer"
                assert unchanged_task.effective_profile.value == "designer"
                assert (await api.delete(f"/api/agents/{agent_id}")).status_code == 204
                for item in (task_item, agent_item):
                    try:
                        await assemble_graph_dispatch_context(sessions, item, worktree_path=str(root))
                    except AgentNotFoundError as error:
                        assert agent_id in str(error)
                    else:
                        raise AssertionError("deleted binding silently assembled")
                evidence["identity_profile_matrix"] = matrix
                evidence["rename_and_missing_id"] = {"rename_retained_prompt": True, "old_name_reuse_ignored": True,
                    "agent_profile_edit_seen_only_without_task_profile": True, "deleted_id_fails_both_contexts": True}

                # Read real domain responses after the unused root hierarchy was deleted.
                responses = []
                for path in ("/api/runs/validator-missing", "/api/routines/validator-missing", "/api/agents/validator-missing"):
                    response = await api.get(path)
                    assert response.status_code == 404
                    responses.append({"path": path, "status": response.status_code, "body": response.json()})
                assert importlib.util.find_spec("orchestrator.errors") is None
                evidence["domain_errors"] = responses

                # Exercise the production recovery method with a live root and a child
                # which keeps writing after root-only recovery returns.
                child_pid_file = root / "child.pid"
                child_marker = root / "child.log"
                child_code = (
                    "import pathlib,sys,time; p=pathlib.Path(sys.argv[1]); "
                    "\nwhile True:\n p.open('a').write('x'); time.sleep(.01)\n"
                )
                root_code = (
                    "import pathlib,subprocess,sys,time\n"
                    "child=subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]], "
                    "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
                    "pathlib.Path(sys.argv[3]).write_text(str(child.pid))\n"
                    "time.sleep(60)\n"
                )
                process = await asyncio.create_subprocess_exec(
                    sys.executable, "-c", root_code, child_code, str(child_marker), str(child_pid_file),
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL)
                child_identity = None
                root_identity = read_runner_process_identity(process.pid)
                assert root_identity is not None
                try:
                    async with asyncio.timeout(5):
                        while not child_pid_file.exists() or not child_marker.exists() or child_marker.stat().st_size == 0:
                            await asyncio.sleep(.01)
                    child_identity = read_runner_process_identity(int(child_pid_file.read_text()))
                    assert child_identity is not None
                    await executor._record_runner_runtime_observation(after, runner_type="cli_subprocess",
                        identity=root_identity, state="exact_identity_available", reason="independent root/child probe")
                    await executor._ensure_previous_writer_gone(after.run_id, after.execution_id)
                    root_state = observe_runner_process(root_identity)
                    child_state = observe_runner_process(child_identity)
                    assert root_state is RunnerProcessState.GONE
                    assert child_state is RunnerProcessState.ALIVE
                    prior = child_marker.stat().st_size
                    await asyncio.sleep(.05)
                    assert child_marker.stat().st_size > prior
                    evidence["root_only_recovery"] = {"immediate_root_state": root_state.value,
                        "immediate_child_state": child_state.value, "child_continued_writing": True,
                        "caller_wait_before_root_observation": False}
                finally:
                    for identity in (root_identity, child_identity):
                        if identity is not None and observe_runner_process(identity) is RunnerProcessState.ALIVE:
                            signal_exact_runner_process(identity, force=True)
                    await process.wait()

                # Real macOS access-denied process inspection. Sentinel can never match PID 1,
                # so this cannot signal that process even if access later becomes available.
                inaccessible = RunnerProcessIdentity(pid=1, create_time=0, command_sha256="0" * 64)
                observed = observe_runner_process(inaccessible)
                if observed is RunnerProcessState.UNKNOWN:
                    await executor._record_runner_runtime_observation(after, runner_type="cli_subprocess",
                        identity=inaccessible, state="exact_identity_available", reason="validator unknown-observation probe")
                    try:
                        await executor._ensure_previous_writer_gone(after.run_id, after.execution_id)
                    except ProcessQuiescenceError as error:
                        assert "state=unknown" in str(error)
                        evidence["unknown_executor"] = str(error)
                    else:
                        raise AssertionError("unknown exact process observation accepted")
                    async with sessions() as session:
                        session.add(GraphConflictResolutionJobModel(job_id="interrupted-conflict", run_id=after.run_id,
                            active_run_id=after.run_id, status="running", runner_type="cli_subprocess", runner_config={},
                            conflict_files=["file.txt"], runner_runtime_mode="host_process",
                            runner_process_identity=dataclasses.asdict(inaccessible), created_at=clock.now()))
                        await session.commit()
                    jobs = GraphConflictResolutionJobs(sessions, clock=clock.now)
                    await jobs.recover_interrupted()
                    async with sessions() as session:
                        row = await session.get(GraphConflictResolutionJobModel, "interrupted-conflict")
                        assert row.status == "recovery_needed" and row.active_run_id == after.run_id
                        assert row.finished_at is None and "state=unknown" in row.error
                    assert await jobs.has_active(after.run_id)
                    evidence["unknown_conflict"] = {"status": row.status, "reservation": row.active_run_id,
                        "finished_at": row.finished_at, "error": row.error}
                else:
                    raise AssertionError(f"host no longer offers UNKNOWN probe: {observed}")

                # Use changed Agent profile, mutable defaults, and explicit model simultaneously;
                # confirm the sealed assignment all the way into the actual JSON-RPC packet.
                routine_path = Path.cwd() / "routines/dynamic-graph-feature/routine.yaml"
                raw = yaml.safe_load(routine_path.read_text())
                routine = RoutineConfig.model_validate(raw["routine"])
                evaluation = ReliablePlanEvaluationConfig.model_validate_json(
                    (Path.cwd() / "tests/fixtures/graph/reliable_plan_fff4f6b7.json").read_text())
                assert (await api.put("/api/agents/default-planner", json={"model_profile": "designer"})).status_code == 200
                assert (await api.put("/api/agent-runners/codex_server/model-profile-defaults", json={
                    "agent_runner_type": "codex_server", "model_profile_defaults": {
                    "architect": "wrong-architect", "designer": "wrong-designer"}})).status_code == 200
                repo = root / "sealed-repo"
                repo.mkdir()
                _init_repo(repo)
                run_id = "sealed-proof"
                await seed_run(sessions, routine, run_id=run_id, clock=clock, id_gen=ids, source_path=str(routine_path),
                    run_config={"feature_spec_path": "docs/dynamic-graph/reliable-plan-execution-contract.md",
                        "feature_spec_content": "Independent sealed assignment probe.", "acceptance_command": "uv run pytest -q",
                        "reliable_plan_skeleton_id": "reliable-plan-fff4f6b7-v1",
                        "reliable_plan_selected_runner_type": "codex_server",
                        "reliable_plan_model_assignments": evaluation.luna_arm.model_dump(mode="json")})
                controller = GraphController(sessions, clock, ids, auto_dispatch=False)
                accepted = await controller.handle_command(run_id, await controller.current_position(run_id), "accept_run", {})
                await controller.handle_command(run_id, accepted.projection_position, "start", {})
                await controller.handle_command(run_id, await controller.current_position(run_id), "schedule_tick",
                    {"base_snapshot_id": "snapshot-0", "max_grants": 1})
                transport = PacketTransport()
                built = []
                def packet_builder(selected, config, *, run_id, phase):
                    built.append({"runner": selected.value, "model": config["model"]})
                    return InProcessPacketCodexAgent(model=config["model"], local_provider="lmstudio", _transport=transport, _environ={})
                executor = GraphDispatchExecutor(sessions, controller,
                    StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER, {"model": "wrong-explicit"}, runner_builder=packet_builder),
                    worktree_path=repo, artifact_store=FilesystemArtifactStore(root / "sealed-artifacts"))
                dispatcher = OutboxDispatcher(sessions, executor, clock)
                await dispatcher.dispatch_pending(run_id=run_id)
                await executor.wait_for_all()
                packet = next(packet for packet in transport.sent if packet.get("method") == "thread/start")
                assert built == [{"runner": "codex_server", "model": "gpt-5.6-sol"}]
                assert packet["params"]["model"] == "gpt-5.6-sol"
                evidence["sealed_assignment"] = {"factory": built, "thread_start_model": packet["params"]["model"]}
        finally:
            await app.state.engine.dispose()
    print(json.dumps(evidence, indent=2, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(main())
