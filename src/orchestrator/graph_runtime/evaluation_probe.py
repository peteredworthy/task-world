"""No-model proof of the frozen five-case public API path.

All source/task/stimulus/oracle bytes are the same server-owned fixtures used
by a real evaluation. The injected adapters supply deterministic answers; these
results qualify infrastructure and never claim real-model reliability.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any, cast

from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, GlobalConfig
from orchestrator.db import init_db
from orchestrator.graph import ReliablePlanScenarioManifest, SequentialIdGenerator
from orchestrator.graph_runtime.controller import GraphController
from orchestrator.graph_runtime.dispatch import GraphDispatchContext, GraphDispatchExecutor
from orchestrator.graph_runtime.evaluation_authority import prepare_frozen_evaluation_repository
from orchestrator.graph_runtime.evaluation_fixtures import (
    EvaluationCaseId,
    FrozenEvaluationFixture,
    evaluation_check_command,
    frozen_evaluation_fixture,
)
from orchestrator.graph_runtime.process_ownership import RunnerOwnedProcessRegistry
from orchestrator.graph_runtime.process_settlement import inspect_execution_resource_settlement
from orchestrator.graph_runtime.reliable_plan_qualification_fixtures import (
    BatchSpec,
    JoinedCaseId,
    JoinedScriptedAgentFactory,
    JoinedScriptedRunner,
)
from orchestrator.graph_runtime.reliable_plan_scenarios import (
    ReliablePlanJoinedCaseRun,
    ReliablePlanQualificationRun,
    run_reliable_plan_product_path_scenarios,
)
from orchestrator.graph_runtime.store import GraphEventStore
from orchestrator.runners import AgentRunner, ExecutionContext, seed_default_agents


class _CrossBatchIsolationEvidence(BaseModel):
    """Observed concurrent owners and the result of cancelling one run."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    successful_run_id: str
    cancelled_run_id: str
    simultaneously_owned: bool
    successful_run_owned_after_cancel: bool
    cancelled_run_owner_drained: bool
    cancelled_run_durably_settled: bool
    replacement_factory_released: bool = False


class _PostStopAdmissionEvidence(BaseModel):
    """A fresh independent batch reached and safely cancelled a real worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    batch_reference: str
    run_id: str
    durably_settled: bool


class FrozenEvaluationProbeResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    evidence_kind: str = "scripted-infrastructure-only"
    workspace: str
    batch_reference: str
    cases: tuple[dict[str, Any], ...]
    refusal_statuses: tuple[int, ...] = ()
    batch_status: str = "incomplete"
    stopped_batch_reference: str | None = None
    stop_refusal_statuses: tuple[int, ...] = ()
    cancelled_batch_reference: str | None = None
    cancelled_case_status: str | None = None
    model_calls: int = 0
    # In-process observations only, not a grant. Their recorded workspace paths
    # may already have been removed when the preflight temporary directory exits.
    joined_run: ReliablePlanJoinedCaseRun | None = Field(default=None, exclude=True, repr=False)
    cross_batch_isolation: _CrossBatchIsolationEvidence | None = Field(
        default=None, exclude=True, repr=False
    )
    post_stop_admission: _PostStopAdmissionEvidence | None = Field(
        default=None, exclude=True, repr=False
    )


class _ProbeClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class _FrozenCaseFactory(JoinedScriptedAgentFactory):
    """Scripted collaborator consumes the complete frozen task and products."""

    def __init__(self, fixture: FrozenEvaluationFixture) -> None:
        self.fixture = fixture
        self.skip_controlled_fault = False
        self.hold_for_cancel: asyncio.Event | None = None
        compatible = (
            "defective-verifier" if fixture.case_id == "verifier-negative" else fixture.case_id
        )
        batches = tuple(
            BatchSpec(
                key=batch.key,
                path=batch.output.path,
                expected=batch.output.content.encode(),
                depends_on=batch.depends_on,
            )
            for batch in fixture.batches
        )
        super().__init__(cast(JoinedCaseId, compatible), batches, ())

    def plan_answer(self) -> dict[str, Any]:
        return {
            "summary": self.fixture.task,
            "batches": [
                {
                    "key": batch.key,
                    "objective": f"Implement the frozen {batch.output.path} contract.",
                    "scope": [batch.output.path],
                    "requirements": ["r1"],
                    "depends_on": list(batch.depends_on),
                    "acceptance": (
                        ["the draft protocol is satisfied"]
                        if self.fixture.case_id == "plan-amendment"
                        else [f"{batch.output.path} must contain exactly {batch.output.content!r}."]
                    ),
                    "checks": [
                        {
                            "name": f"protected {batch.key} check",
                            "command_definition": {
                                "id": f"frozen-{batch.key}-check",
                                "cmd": evaluation_check_command(self.fixture.case_id, batch.key),
                            },
                        }
                    ],
                    "review_points": [
                        "Preserve frozen inputs and inspect the exact candidate bytes."
                    ],
                }
                for batch in self.fixture.batches
            ],
        }

    def _build(
        self,
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
        *,
        run_id: str,
        phase: str,
    ) -> AgentRunner:
        del agent_runner_config, run_id, phase
        if agent_runner_type is not AgentRunnerType.CODEX_SERVER or self._building is None:
            raise ValueError("frozen probe lost its explicitly selected runner")
        return _FrozenCaseRunner(self, self._building)


class _FrozenCaseRunner(JoinedScriptedRunner):
    def __init__(self, factory: _FrozenCaseFactory, dispatch: GraphDispatchContext) -> None:
        super().__init__(factory, dispatch)
        self._frozen = factory

    async def _answer(self, context: ExecutionContext, family: str | None) -> dict[str, Any]:
        task = await asyncio.to_thread((Path(context.working_dir) / "CASE_SPEC.md").read_text)
        if task != self._frozen.fixture.task:
            raise ValueError("scripted phase did not receive the same frozen task as a model")
        answer = await super()._answer(context, family)
        if answer.get("disposition") == "revise_plan":
            answer["reason"] = "PROTOCOL_REVISION.md requires exact amended bytes."
            answer["amendment"]["refinements"][0]["acceptance"] = ["amended-ok followed by one LF"]
        if (
            family == "verification_decision"
            and self._frozen.fixture.required_mismatch_diagnostic is not None
        ):
            for finding in answer["findings"]:
                if finding["grade"] == "F":
                    finding["reason"] = json.dumps(
                        self._frozen.fixture.required_mismatch_diagnostic, sort_keys=True
                    )
        return answer

    async def _write_candidate(self, context: ExecutionContext) -> None:
        if self._frozen.hold_for_cancel is not None:
            self._frozen.hold_for_cancel.set()
            await self._frozen.release_worker.wait()
        stage = self._dispatch.node_payload.get("semantic_stage")
        key = self._dispatch.node_payload.get("declared_batch_id")
        batch = next(batch for batch in self._frozen.fixture.batches if batch.key == key)
        content = batch.output.content
        if (
            batch.first_candidate is not None
            and stage != "corrective_work"
            and not self._frozen.skip_controlled_fault
        ):
            content = batch.first_candidate
        await asyncio.to_thread(
            (Path(context.working_dir) / batch.output.path).write_text, content, encoding="utf-8"
        )
        if stage == "corrective_work":
            self._frozen.corrected = True

    def _verification_should_fail(self) -> bool:
        return False if self._frozen.skip_controlled_fault else super()._verification_should_fail()


async def run_frozen_evaluation_api_probe(root: Path) -> FrozenEvaluationProbeResult:
    """Prepare, preflight, create, start and independently inspect all five cases."""
    from orchestrator.api import create_app
    from orchestrator.workflow import GraphRunDriver, SignalConsumer, WorkflowService

    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if (root / "probe.db").exists():
        raise ValueError("frozen evaluation probe requires a fresh workspace")
    repos = root / "repos"
    repos.mkdir()
    case_ids: tuple[EvaluationCaseId, ...] = (
        "single-batch",
        "dependent-batches",
        "correction",
        "plan-amendment",
        "verifier-negative",
    )
    for case_id in case_ids:
        await asyncio.to_thread(prepare_frozen_evaluation_repository, repos / case_id, case_id)
    global_config = GlobalConfig.model_validate(
        {
            "paths": {
                "repos_dir": str(repos),
                "worktrees_dir": str(root / "worktrees"),
            }
        }
    )
    app = create_app(db_path=str(root / "probe.db"), routine_dirs=[], global_config=global_config)
    app.state.codex_models_fn = lambda: ["gpt-5.6-sol", "gpt-5.6-luna"]
    cached_qualification: ReliablePlanQualificationRun | None = None

    async def qualification_once(
        manifest: ReliablePlanScenarioManifest,
        *,
        root: Path,
    ) -> ReliablePlanQualificationRun:
        nonlocal cached_qualification
        if cached_qualification is None:
            cached_qualification = await run_reliable_plan_product_path_scenarios(
                manifest, root=root
            )
        elif cached_qualification.qualification.manifest != manifest:
            raise ValueError("cannot reuse qualification evidence for a different contract")
        return cached_qualification

    app.state.reliable_plan_qualifier = qualification_once
    await init_db(app.state.engine)
    sessions = app.state.session_factory
    async with sessions() as session:
        await seed_default_agents(session)
        await session.commit()
    registry = RunnerOwnedProcessRegistry()
    factories: dict[str, list[_FrozenCaseFactory]] = {}
    executors: list[GraphDispatchExecutor] = []
    executors_by_run: dict[str, list[GraphDispatchExecutor]] = {}
    skip_fault_runs: set[str] = set()
    held_workers: dict[str, asyncio.Event] = {}
    released_workers: dict[str, asyncio.Event] = {}
    clock = _ProbeClock()
    ids = SequentialIdGenerator()

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    def build_factory(run_id: str, fixture: FrozenEvaluationFixture) -> _FrozenCaseFactory:
        """Bind a worker hold to the run, including replacement runtimes."""
        factory = _FrozenCaseFactory(fixture)
        factory.skip_controlled_fault = run_id in skip_fault_runs
        factory.hold_for_cancel = held_workers.get(run_id)
        if run_id in released_workers:
            factory.release_worker = released_workers[run_id]
        factories.setdefault(run_id, []).append(factory)
        return factory

    def runtime_builder(*args: Any, **kwargs: Any) -> tuple[GraphController, GraphDispatchExecutor]:
        del args
        worktree = cast(Path, kwargs["worktree_path"])
        fixture = next(
            frozen_evaluation_fixture(case_id)
            for case_id in case_ids
            if (worktree / "CASE_SPEC.md").read_text() == frozen_evaluation_fixture(case_id).task
        )
        manifest = json.loads((worktree / ".worktree-manifest.json").read_text())
        run_id = manifest["run_id"]
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("frozen worktree manifest has no run identity")
        factory = build_factory(run_id, fixture)
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            factory,
            worktree_path=worktree,
            artifact_store=FilesystemArtifactStore(root / "artifacts"),
            process_registry=registry,
        )
        executors.append(executor)
        executors_by_run.setdefault(run_id, []).append(executor)
        return controller, executor

    driver = GraphRunDriver(
        sessions,
        create_service,
        clock=clock,
        id_gen=ids,
        runtime_builder=runtime_builder,
        process_registry=registry,
    )
    outcomes: dict[str, asyncio.Future[Any]] = {}

    async def graph_runner(run_id: str) -> None:
        try:
            outcome = await driver.run(run_id)
        except BaseException as exc:
            if run_id in outcomes and not outcomes[run_id].done():
                outcomes[run_id].set_exception(exc)
            raise
        else:
            if run_id in outcomes and not outcomes[run_id].done():
                outcomes[run_id].set_result(outcome)

    consumer = SignalConsumer(
        sessions,
        create_service,
        graph_runner=graph_runner,
        graph_execution_quiescence_preparer=registry.prepare_run_quiescence,
        graph_execution_quiescer=registry.quiesce_run,
        graph_safe_effect_drainer=driver.quiesce_run,
        graph_semantic_workspace_reconciler=driver.reconcile_semantic_workspaces,
        graph_owner_checker=registry.has_run_owners,
        workflow_preparer=app.state.graph_worktree_preparer.prepare,
        liveness_clock=clock,
    )
    cases: list[dict[str, Any]] = []
    refusals: list[int] = []
    await consumer.start()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://probe", timeout=900
        ) as client:
            card = (await client.get("/api/runs/reliable-plan-evaluation/manifest")).json()
            preflight_request = {
                "card_sha256": card["card_sha256"],
                "selected_runner_type": "codex_server",
                "cases": [
                    {"case_id": case_id, "repo_name": case_id, "branch": "main"}
                    for case_id in reversed(case_ids)
                ],
            }
            response = await client.post(
                "/api/runs/reliable-plan-evaluation/preflight",
                json=preflight_request,
            )
            if response.status_code != 201:
                raise ValueError("frozen API preflight failed: " + response.text)
            prepared = response.json()
            await asyncio.to_thread(
                (root / "prepared-bundle.json").write_text,
                json.dumps(prepared, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            created_runs: dict[str, str] = {}
            out_of_order = prepared["case_requests"][1]
            response = await client.post("/api/runs", json=out_of_order["create_request"])
            if response.status_code != 201:
                raise ValueError("out-of-order draft preparation failed: " + response.text)
            created_runs[out_of_order["case_id"]] = response.json()["id"]
            refused = await client.post(f"/api/runs/{response.json()['id']}/start", json={})
            if refused.status_code != 422:
                raise ValueError("out-of-order model start was not refused: " + refused.text)
            refusals.append(refused.status_code)

            async def exercise_case(
                entry: dict[str, Any], run_id: str, *, expected_pass: bool
            ) -> dict[str, Any]:
                outcomes[run_id] = asyncio.get_running_loop().create_future()
                response = await client.post(f"/api/runs/{run_id}/start", json={})
                if response.status_code != 202:
                    raise ValueError("frozen API start failed: " + response.text)
                try:
                    await asyncio.wait_for(asyncio.shield(outcomes[run_id]), timeout=300)
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if entry["case_id"] != "verifier-negative" or (
                        current is not None and current.cancelling()
                    ):
                        raise
                except Exception:
                    # Preserve failure evidence; the public readback below
                    # establishes whether the declared outcome really occurred.
                    if entry["case_id"] != "verifier-negative":
                        raise
                detail: dict[str, Any] = {}
                for _ in range(500):
                    detail = (await client.get(f"/api/runs/{run_id}")).json()
                    if detail["status"] in {"completed", "paused", "failed", "cancelled"}:
                        break
                    await asyncio.sleep(0.01)
                for executor in executors_by_run.get(run_id, ()):
                    await executor.wait_for_all(timeout_seconds=10)
                pending = await client.get(f"/api/runs/reliable-plan-evaluation/results/{run_id}")
                if pending.status_code != 409:
                    raise ValueError("unrecorded verdict was not pending: " + pending.text)
                if registry.has_run_owners(run_id):
                    raise ValueError("frozen API probe left an execution owner")
                recorded = await client.post(
                    f"/api/runs/reliable-plan-evaluation/results/{run_id}/record", json={}
                )
                if (
                    recorded.status_code != 200
                    or recorded.json()["verdict"]["passed"] is not expected_pass
                ):
                    raise ValueError(
                        "terminal case verdict could not advance batch: " + recorded.text
                    )
                result = await client.get(f"/api/runs/reliable-plan-evaluation/results/{run_id}")
                if result.status_code != 200 or result.json() != recorded.json()["verdict"]:
                    raise ValueError("recorded verdict readback changed: " + result.text)
                digest = await client.get(f"/api/runs/{run_id}/evidence-digest")
                if digest.status_code != 200:
                    raise ValueError("frozen budget readback failed: " + digest.text)
                return {
                    "case_id": entry["case_id"],
                    "run_id": run_id,
                    "status": detail["status"],
                    "oracle": result.json(),
                    "owned_processes": 0,
                    "effort_accounting": digest.json()["effort_accounting"],
                }

            async def cancel_and_settle(run_id: str) -> dict[str, Any]:
                """Cancel one held real worker and verify its durable resources."""
                if not registry.has_run_owners(run_id):
                    raise ValueError("held evaluation worker has no active owner")
                response = await client.post(f"/api/runs/{run_id}/cancel", json={})
                if response.status_code != 202:
                    raise ValueError("cancel request refused: " + response.text)
                async with asyncio.timeout(60):
                    while True:
                        detail = (await client.get(f"/api/runs/{run_id}")).json()
                        if detail["status"] == "cancelled" and not registry.has_run_owners(run_id):
                            break
                        await asyncio.sleep(0.01)
                for executor in executors_by_run.get(run_id, ()):
                    await executor.wait_for_all(timeout_seconds=10)
                async with sessions() as session:
                    projection, _, _ = await GraphEventStore(session).load_projection_with_tail(
                        run_id
                    )
                    violations = await inspect_execution_resource_settlement(
                        session, run_id=run_id, projection=projection
                    )
                if violations:
                    raise ValueError(
                        "cancelled batch retained unsettled resources: " + "; ".join(violations)
                    )
                outcome = outcomes[run_id]
                if outcome.done() and not outcome.cancelled():
                    outcome.exception()
                return detail

            async def record_cancelled_batch(
                run_id: str, batch: dict[str, Any], *, artifact_name: str
            ) -> None:
                recorded = await client.post(
                    f"/api/runs/reliable-plan-evaluation/results/{run_id}/record", json={}
                )
                if recorded.status_code != 200 or recorded.json()["verdict"]["passed"]:
                    raise ValueError(
                        "quiesced unexpected cancellation did not record failed verdict: "
                        + recorded.text
                    )
                result = (
                    await client.get(
                        f"/api/runs/reliable-plan-evaluation/batches/{batch['batch']['reference']}/results"
                    )
                ).json()
                if result["status"] != "failed" or result["stop"] is None:
                    raise ValueError("safely quiesced cancellation did not latch batch stop")
                await asyncio.to_thread(
                    (root / artifact_name).write_text,
                    json.dumps(result, indent=2) + "\n",
                    encoding="utf-8",
                )

            # Exercise all instruction-identity counterexamples before any
            # other batch starts. Each batch binds these same Agent identities.
            first_entry = prepared["case_requests"][0]
            altered = deepcopy(first_entry["create_request"])
            altered["config"]["unfrozen_override"] = True
            refused = await client.post("/api/runs", json=altered)
            if refused.status_code != 422:
                raise ValueError("altered frozen request was not refused: " + refused.text)
            refusals.append(refused.status_code)
            response = await client.post("/api/runs", json=first_entry["create_request"])
            if response.status_code != 201:
                raise ValueError("frozen API create failed: " + response.text)
            first_run_id = response.json()["id"]
            created_runs[first_entry["case_id"]] = first_run_id
            replay = await client.post("/api/runs", json=first_entry["create_request"])
            if replay.status_code != 409:
                raise ValueError("consumed frozen request replay was not refused: " + replay.text)
            refusals.append(replay.status_code)
            unsettled = await client.post(
                f"/api/runs/reliable-plan-evaluation/results/{first_run_id}/record", json={}
            )
            if unsettled.status_code != 409:
                raise ValueError("unsettled case was given a terminal verdict: " + unsettled.text)
            refusals.append(unsettled.status_code)
            builder = (await client.get("/api/agents/default-builder")).json()
            renamed = await client.put(
                "/api/agents/default-builder", json={"name": "Renamed frozen builder"}
            )
            if renamed.status_code != 200:
                raise ValueError("Agent rename failed: " + renamed.text)
            changed = await client.put(
                "/api/agents/default-builder",
                json={"system_prompt": builder["system_prompt"] + "\nUnfrozen prompt override."},
            )
            if changed.status_code != 200:
                raise ValueError("Agent prompt counterexample setup failed")
            refused = await client.post(f"/api/runs/{first_run_id}/start", json={})
            if refused.status_code != 422:
                raise ValueError("changed Agent prompt did not refuse frozen start")
            refusals.append(refused.status_code)
            await client.put(
                "/api/agents/default-builder", json={"system_prompt": builder["system_prompt"]}
            )
            await client.put(
                "/api/agents/default-builder",
                json={
                    "model_profile": "architect"
                    if builder["model_profile"] != "architect"
                    else "coder",
                },
            )
            refused = await client.post(f"/api/runs/{first_run_id}/start", json={})
            if refused.status_code != 422:
                raise ValueError("changed Agent profile did not refuse frozen start")
            refusals.append(refused.status_code)
            await client.put(
                "/api/agents/default-builder", json={"model_profile": builder["model_profile"]}
            )
            await client.delete("/api/agents/default-builder")
            refused = await client.post(f"/api/runs/{first_run_id}/start", json={})
            if (
                refused.status_code != 422
                or (await client.get("/api/agents/default-builder")).status_code != 404
            ):
                raise ValueError("missing Agent instructions were silently recreated or accepted")
            refusals.append(refused.status_code)
            # Explicit disposable-fixture repair, never authority-side reseeding.
            async with sessions() as agent_session:
                await seed_default_agents(agent_session)
            await client.put("/api/agents/default-builder", json={"name": "Renamed frozen builder"})

            # The first worker can begin while independent batch authority is
            # prepared, but must wait at its real execution barrier until the
            # cancellation chain proves that its peer is also owned.
            held_workers[first_run_id] = asyncio.Event()
            released_workers[first_run_id] = asyncio.Event()

            async def prepare_secondary_batches() -> tuple[dict[str, Any], dict[str, Any], str]:
                response = await client.post(
                    "/api/runs/reliable-plan-evaluation/preflight", json=preflight_request
                )
                if response.status_code != 201:
                    raise ValueError("adversarial batch preflight failed: " + response.text)
                stopped_batch: dict[str, Any] = response.json()
                response = await client.post(
                    "/api/runs/reliable-plan-evaluation/preflight", json=preflight_request
                )
                if response.status_code != 201:
                    raise ValueError("cancelled batch preflight failed: " + response.text)
                cancelled_batch: dict[str, Any] = response.json()
                if (
                    len(
                        {
                            prepared["batch"]["reference"],
                            stopped_batch["batch"]["reference"],
                            cancelled_batch["batch"]["reference"],
                        }
                    )
                    != 3
                ):
                    raise ValueError("independent batches did not receive distinct authority")
                response = await client.post(
                    "/api/runs", json=cancelled_batch["case_requests"][0]["create_request"]
                )
                if response.status_code != 201:
                    raise ValueError("cancelled case creation failed: " + response.text)
                cancelled_run_id: str = response.json()["id"]
                held_workers[cancelled_run_id] = asyncio.Event()
                released_workers[cancelled_run_id] = asyncio.Event()
                return stopped_batch, cancelled_batch, cancelled_run_id

            async def successful_batch() -> dict[str, Any]:
                for entry in prepared["case_requests"]:
                    if entry["case_id"] in created_runs:
                        run_id = created_runs[entry["case_id"]]
                    else:
                        response = await client.post("/api/runs", json=entry["create_request"])
                        if response.status_code != 201:
                            raise ValueError("frozen API create failed: " + response.text)
                        run_id = response.json()["id"]
                    # The case verdict must be durable before the next case starts.
                    cases.append(await exercise_case(entry, run_id, expected_pass=True))
                    await asyncio.to_thread(
                        (root / "case-results.json").write_text,
                        json.dumps(cases, sort_keys=True, indent=2) + "\n",
                        encoding="utf-8",
                    )
                result = (
                    await client.get(
                        f"/api/runs/reliable-plan-evaluation/batches/{prepared['batch']['reference']}/results"
                    )
                ).json()
                if result["status"] != "passed" or not result["complete"]:
                    raise ValueError("five independent verdicts did not complete the fixed batch")
                return result

            async def adversarial_batch() -> tuple[str, list[int], _PostStopAdmissionEvidence]:
                # Skip the frozen correction stimulus, so correct final bytes
                # alone cannot satisfy the causal oracle or admit the next case.
                for index, entry in enumerate(stopped_batch["case_requests"][:3]):
                    response = await client.post("/api/runs", json=entry["create_request"])
                    if response.status_code != 201:
                        raise ValueError("adversarial case creation failed: " + response.text)
                    run_id = response.json()["id"]
                    if index == 2:
                        skip_fault_runs.add(run_id)
                    outcome = await exercise_case(entry, run_id, expected_pass=index != 2)
                    if index == 2 and outcome["status"] != "completed":
                        raise ValueError(
                            "false-acceptance counterexample did not complete its wrong protocol"
                        )
                next_entry = stopped_batch["case_requests"][3]
                response = await client.post("/api/runs", json=next_entry["create_request"])
                if response.status_code != 201:
                    raise ValueError("stopped-case draft creation failed: " + response.text)
                next_run_id = response.json()["id"]
                refused = await client.post(f"/api/runs/{next_run_id}/start", json={})
                if refused.status_code != 422:
                    raise ValueError(
                        "failed oracle did not stop later model admission: " + refused.text
                    )
                result = (
                    await client.get(
                        f"/api/runs/reliable-plan-evaluation/batches/{stopped_batch['batch']['reference']}/results"
                    )
                ).json()
                if result["status"] != "failed" or result["stop"] is None:
                    raise ValueError("failed protected verdict did not persist a batch stop")
                await asyncio.to_thread(
                    (root / "stopped-batch.json").write_text,
                    json.dumps(result, indent=2) + "\n",
                    encoding="utf-8",
                )
                # A durable stop must not poison admission to a newly issued,
                # independent batch. This preflight happens only after the
                # failed verdict and its stop have both been read back.
                response = await client.post(
                    "/api/runs/reliable-plan-evaluation/preflight", json=preflight_request
                )
                if response.status_code != 201:
                    raise ValueError("post-stop batch preflight failed: " + response.text)
                post_stop_batch = response.json()
                post_stop_reference = post_stop_batch["batch"]["reference"]
                if post_stop_reference in {
                    prepared["batch"]["reference"],
                    stopped_batch["batch"]["reference"],
                    cancelled_batch["batch"]["reference"],
                }:
                    raise ValueError("post-stop batch reused prior batch authority")
                response = await client.post(
                    "/api/runs", json=post_stop_batch["case_requests"][0]["create_request"]
                )
                if response.status_code != 201:
                    raise ValueError("post-stop case creation failed: " + response.text)
                post_stop_run_id = response.json()["id"]
                held_workers[post_stop_run_id] = asyncio.Event()
                released_workers[post_stop_run_id] = asyncio.Event()
                outcomes[post_stop_run_id] = asyncio.get_running_loop().create_future()
                response = await client.post(f"/api/runs/{post_stop_run_id}/start", json={})
                if response.status_code != 202:
                    raise ValueError("post-stop independent start failed: " + response.text)
                await asyncio.wait_for(held_workers[post_stop_run_id].wait(), timeout=60)
                await cancel_and_settle(post_stop_run_id)
                await record_cancelled_batch(
                    post_stop_run_id, post_stop_batch, artifact_name="post-stop-batch.json"
                )
                return (
                    next_run_id,
                    [refused.status_code],
                    _PostStopAdmissionEvidence(
                        batch_reference=post_stop_reference,
                        run_id=post_stop_run_id,
                        durably_settled=True,
                    ),
                )

            async def cancelled_batch_case() -> tuple[dict[str, Any], _CrossBatchIsolationEvidence]:
                outcomes[cancelled_run_id] = asyncio.get_running_loop().create_future()
                try:
                    response = await client.post(f"/api/runs/{cancelled_run_id}/start", json={})
                    if response.status_code != 202:
                        raise ValueError("cancelled case start failed: " + response.text)
                    await asyncio.wait_for(held_workers[cancelled_run_id].wait(), timeout=60)
                    await asyncio.wait_for(held_workers[first_run_id].wait(), timeout=300)
                    if not (
                        registry.has_run_owners(first_run_id)
                        and registry.has_run_owners(cancelled_run_id)
                    ):
                        raise ValueError("independent evaluation workers were not owned together")
                    detail = await cancel_and_settle(cancelled_run_id)
                    if not registry.has_run_owners(first_run_id):
                        raise ValueError("cancelling one batch released the other batch's owner")
                    isolation = _CrossBatchIsolationEvidence(
                        successful_run_id=first_run_id,
                        cancelled_run_id=cancelled_run_id,
                        simultaneously_owned=True,
                        successful_run_owned_after_cancel=True,
                        cancelled_run_owner_drained=True,
                        cancelled_run_durably_settled=True,
                    )
                finally:
                    # On failure, releasing the peer also allows the consumer's
                    # normal quiescence cleanup to drain its exact owner. Every
                    # replacement factory shares this same per-run event.
                    released_workers[first_run_id].set()

                await record_cancelled_batch(
                    cancelled_run_id, cancelled_batch, artifact_name="cancelled-batch.json"
                )
                return detail, isolation

            # A single consumer drives all three independently authorized
            # batches. A failure cancels sibling chains before normal runtime
            # shutdown joins every owned graph execution.
            try:
                async with asyncio.TaskGroup() as group:
                    try:
                        successful_task = group.create_task(successful_batch())
                        (
                            stopped_batch,
                            cancelled_batch,
                            cancelled_run_id,
                        ) = await prepare_secondary_batches()
                        adversarial_task = group.create_task(adversarial_batch())
                        cancelled_task = group.create_task(cancelled_batch_case())
                    except BaseException:
                        # Preparation can fail before the chain that normally
                        # releases this barrier has been started.
                        released_workers[first_run_id].set()
                        raise
            except BaseExceptionGroup as errors:
                if len(errors.exceptions) == 1:
                    raise errors.exceptions[0] from errors
                raise
            finally:
                # A preflight failure can abort the TaskGroup before the
                # cancellation chain exists, so that chain's finally block is
                # not sufficient to release the first worker during cleanup.
                released_workers[first_run_id].set()
            batch_result = successful_task.result()
            next_run_id, stop_refusals, post_stop_admission = adversarial_task.result()
            cancelled_detail, cross_batch_isolation = cancelled_task.result()
            replacement = build_factory(first_run_id, factories[first_run_id][0].fixture)
            if (
                replacement.hold_for_cancel is not held_workers[first_run_id]
                or replacement.release_worker is not released_workers[first_run_id]
                or not replacement.release_worker.is_set()
            ):
                raise ValueError("replacement runtime lost its released worker gate")
            # The same gate used by a newly built runtime must never re-block.
            await replacement.release_worker.wait()
            cross_batch_isolation = cross_batch_isolation.model_copy(
                update={"replacement_factory_released": True}
            )
            await consumer.stop()
            restarted = create_app(
                db_path=str(root / "probe.db"), routine_dirs=[], global_config=global_config
            )
            await init_db(restarted.state.engine)
            try:
                async with AsyncClient(
                    transport=ASGITransport(app=restarted), base_url="http://restarted"
                ) as fresh:
                    refused = await fresh.post(f"/api/runs/{next_run_id}/start", json={})
                    if refused.status_code != 422:
                        raise ValueError("server replacement erased the durable batch stop")
                    stop_refusals.append(refused.status_code)
            finally:
                await restarted.state.engine.dispose()
            return FrozenEvaluationProbeResult(
                workspace=str(root),
                batch_reference=prepared["batch"]["reference"],
                cases=tuple(cases),
                refusal_statuses=tuple(refusals),
                batch_status=batch_result["status"],
                stopped_batch_reference=stopped_batch["batch"]["reference"],
                stop_refusal_statuses=tuple(stop_refusals),
                cancelled_batch_reference=cancelled_batch["batch"]["reference"],
                cancelled_case_status=cancelled_detail["status"],
                joined_run=(cached_qualification.joined_run if cached_qualification else None),
                cross_batch_isolation=cross_batch_isolation,
                post_stop_admission=post_stop_admission,
            )
    finally:
        await consumer.stop()
        for executor in executors:
            await executor.wait_for_all(timeout_seconds=10)
        for outcome in outcomes.values():
            if outcome.done() and not outcome.cancelled():
                outcome.exception()
        await app.state.engine.dispose()
