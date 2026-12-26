"""No-model proof of the frozen five-case public API path.

All source/task/stimulus/oracle bytes are the same server-owned fixtures used
by a real evaluation. The injected adapters supply deterministic answers; these
results qualify infrastructure and never claim real-model reliability.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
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
from orchestrator.graph_runtime.joined_reliable_plan_driver import CASE_HANG_GUARD_SECONDS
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
        self.hold_first_execution = False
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
        if self._frozen.hold_first_execution:
            await self._hold()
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

    async def _hold(self) -> None:
        if self._frozen.hold_for_cancel is not None:
            self._frozen.hold_for_cancel.set()
            await self._frozen.release_worker.wait()

    async def _write_candidate(self, context: ExecutionContext) -> None:
        await self._hold()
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


_CASE_IDS: tuple[EvaluationCaseId, ...] = (
    "single-batch",
    "dependent-batches",
    "correction",
    "plan-amendment",
    "verifier-negative",
)


class FrozenEvaluationBench:
    """A disposable API server that runs frozen cases with scripted runners.

    Each method is one phase of the frozen probe and raises ``ValueError`` when
    the product breaks its contract, so a phase can also be qualified alone.
    """

    def __init__(self, root: Path, qualifier: Callable[..., Awaitable[Any]]) -> None:
        from orchestrator.api import create_app
        from orchestrator.workflow import GraphRunDriver, SignalConsumer, WorkflowService

        self.root = root
        self.global_config = GlobalConfig.model_validate(
            {
                "paths": {
                    "repos_dir": str(root / "repos"),
                    "worktrees_dir": str(root / "worktrees"),
                }
            }
        )
        self.app = create_app(
            db_path=str(root / "probe.db"), routine_dirs=[], global_config=self.global_config
        )
        self.app.state.codex_models_fn = lambda: ["gpt-5.6-sol", "gpt-5.6-luna"]
        self.app.state.reliable_plan_qualifier = qualifier
        self.sessions = self.app.state.session_factory
        self.client = AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://probe", timeout=900
        )
        self.registry = RunnerOwnedProcessRegistry()
        self.skip_fault_runs: set[str] = set()
        self._factories: dict[str, list[_FrozenCaseFactory]] = {}
        self._executors: dict[str, list[GraphDispatchExecutor]] = {}
        self._held: dict[str, asyncio.Event] = {}
        self._held_at_start: set[str] = set()
        self._released: dict[str, asyncio.Event] = {}
        self._outcomes: dict[str, asyncio.Future[Any]] = {}
        self._preflight_request: dict[str, Any] = {}
        self._clock = _ProbeClock()
        self._ids = SequentialIdGenerator()

        async def create_service(session: AsyncSession) -> WorkflowService:
            return WorkflowService(session)

        self._driver = GraphRunDriver(
            self.sessions,
            create_service,
            clock=self._clock,
            id_gen=self._ids,
            runtime_builder=self._build_runtime,
            process_registry=self.registry,
        )
        self._consumer = SignalConsumer(
            self.sessions,
            create_service,
            poll_interval=0.5,
            graph_runner=self._run_graph,
            graph_execution_quiescence_preparer=self.registry.prepare_run_quiescence,
            graph_execution_quiescer=self.registry.quiesce_run,
            graph_safe_effect_drainer=self._driver.quiesce_run,
            graph_semantic_workspace_reconciler=self._driver.reconcile_semantic_workspaces,
            graph_owner_checker=self.registry.has_run_owners,
            workflow_preparer=self.app.state.graph_worktree_preparer.prepare,
            liveness_clock=self._clock,
        )

    async def open(self) -> None:
        for case_id in _CASE_IDS:
            await asyncio.to_thread(
                prepare_frozen_evaluation_repository, self.root / "repos" / case_id, case_id
            )
        await init_db(self.app.state.engine)
        async with self.sessions() as session:
            await seed_default_agents(session)
            await session.commit()
        await self._consumer.start()

    async def close(self) -> None:
        await self.stop_consumer()
        for executors in self._executors.values():
            for executor in executors:
                await executor.wait_for_all(timeout_seconds=10)
        for outcome in self._outcomes.values():
            if outcome.done() and not outcome.cancelled():
                outcome.exception()
        await self.client.aclose()
        await self.app.state.engine.dispose()

    async def stop_consumer(self) -> None:
        await self._consumer.stop()

    def _build_factory(self, run_id: str, fixture: FrozenEvaluationFixture) -> _FrozenCaseFactory:
        """Bind a worker hold to the run, including replacement runtimes."""
        factory = _FrozenCaseFactory(fixture)
        factory.skip_controlled_fault = run_id in self.skip_fault_runs
        factory.hold_for_cancel = self._held.get(run_id)
        factory.hold_first_execution = run_id in self._held_at_start
        if run_id in self._released:
            factory.release_worker = self._released[run_id]
        self._factories.setdefault(run_id, []).append(factory)
        return factory

    def _build_runtime(
        self, *args: Any, **kwargs: Any
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        del args
        worktree = cast(Path, kwargs["worktree_path"])
        fixture = next(
            frozen_evaluation_fixture(case_id)
            for case_id in _CASE_IDS
            if (worktree / "CASE_SPEC.md").read_text() == frozen_evaluation_fixture(case_id).task
        )
        manifest = json.loads((worktree / ".worktree-manifest.json").read_text())
        run_id = manifest["run_id"]
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("frozen worktree manifest has no run identity")
        factory = self._build_factory(run_id, fixture)
        controller = GraphController(
            self.sessions,
            self._clock,
            self._ids,
            auto_dispatch=False,
            journal_max_bytes=self.global_config.journal.max_bytes,
        )
        executor = GraphDispatchExecutor(
            self.sessions,
            controller,
            factory,
            worktree_path=worktree,
            artifact_store=FilesystemArtifactStore(self.root / "artifacts"),
            process_registry=self.registry,
        )
        self._executors.setdefault(run_id, []).append(executor)
        return controller, executor

    async def _run_graph(self, run_id: str) -> None:
        try:
            outcome = await self._driver.run(run_id)
        except BaseException as exc:
            if run_id in self._outcomes and not self._outcomes[run_id].done():
                self._outcomes[run_id].set_exception(exc)
            raise
        else:
            if run_id in self._outcomes and not self._outcomes[run_id].done():
                self._outcomes[run_id].set_result(outcome)

    async def preflight(self, purpose: str = "frozen API") -> dict[str, Any]:
        """Issue a new independent batch of the five fixed cases."""
        if not self._preflight_request:
            card = (await self.client.get("/api/runs/reliable-plan-evaluation/manifest")).json()
            self._preflight_request = {
                "card_sha256": card["card_sha256"],
                "selected_runner_type": "codex_server",
                "cases": [
                    {"case_id": case_id, "repo_name": case_id, "branch": "main"}
                    for case_id in reversed(_CASE_IDS)
                ],
            }
        response = await self.client.post(
            "/api/runs/reliable-plan-evaluation/preflight", json=self._preflight_request
        )
        if response.status_code != 201:
            raise ValueError(f"{purpose} preflight failed: " + response.text)
        bundle: dict[str, Any] = response.json()
        return bundle

    async def create(self, entry: dict[str, Any], purpose: str = "frozen API create") -> str:
        response = await self.client.post("/api/runs", json=entry["create_request"])
        if response.status_code != 201:
            raise ValueError(f"{purpose} failed: " + response.text)
        return str(response.json()["id"])

    async def start(self, run_id: str, purpose: str = "frozen API start") -> None:
        self._outcomes[run_id] = asyncio.get_running_loop().create_future()
        response = await self.client.post(f"/api/runs/{run_id}/start", json={})
        if response.status_code != 202:
            raise ValueError(f"{purpose} failed: " + response.text)

    async def refused_start(self, run_id: str, failure: str) -> int:
        """Require that this run may not start; return the refusal status."""
        refused = await self.client.post(f"/api/runs/{run_id}/start", json={})
        if refused.status_code != 422:
            raise ValueError(f"{failure}: " + refused.text)
        return refused.status_code

    def hold_worker(self, run_id: str, *, first_execution: bool = False) -> None:
        """Make the run wait inside its first implementation, or its first execution."""
        self._held[run_id] = asyncio.Event()
        self._released[run_id] = asyncio.Event()
        if first_execution:
            self._held_at_start.add(run_id)

    def release_worker(self, run_id: str) -> None:
        self._released[run_id].set()

    async def held_worker(self, run_id: str) -> None:
        """Wait for the held worker, or fail as soon as its run ends without it."""
        held = asyncio.create_task(self._held[run_id].wait())
        waits: set[asyncio.Future[Any]] = {held}
        if run_id in self._outcomes:
            waits.add(self._outcomes[run_id])
        try:
            await asyncio.wait(
                waits, timeout=CASE_HANG_GUARD_SECONDS, return_when=asyncio.FIRST_COMPLETED
            )
            if not held.done():
                raise ValueError("held evaluation worker never started")
        finally:
            held.cancel()

    async def refuse_changed_instructions(
        self, entry: dict[str, Any]
    ) -> tuple[str, tuple[int, ...]]:
        """Create the case and refuse every request or Agent that is not the frozen one."""
        client = self.client
        refusals: list[int] = []
        altered = deepcopy(entry["create_request"])
        altered["config"]["unfrozen_override"] = True
        refused = await client.post("/api/runs", json=altered)
        if refused.status_code != 422:
            raise ValueError("altered frozen request was not refused: " + refused.text)
        refusals.append(refused.status_code)
        run_id = await self.create(entry)
        replay = await client.post("/api/runs", json=entry["create_request"])
        if replay.status_code != 409:
            raise ValueError("consumed frozen request replay was not refused: " + replay.text)
        refusals.append(replay.status_code)
        unsettled = await client.post(
            f"/api/runs/reliable-plan-evaluation/results/{run_id}/record", json={}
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
        refusals.append(
            await self.refused_start(run_id, "changed Agent prompt did not refuse frozen start")
        )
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
        refusals.append(
            await self.refused_start(run_id, "changed Agent profile did not refuse frozen start")
        )
        await client.put(
            "/api/agents/default-builder", json={"model_profile": builder["model_profile"]}
        )
        await client.delete("/api/agents/default-builder")
        missing = "missing Agent instructions were silently recreated or accepted"
        refusals.append(await self.refused_start(run_id, missing))
        if (await client.get("/api/agents/default-builder")).status_code != 404:
            raise ValueError(missing)
        # Explicit disposable-fixture repair, never authority-side reseeding.
        async with self.sessions() as session:
            await seed_default_agents(session)
        await client.put("/api/agents/default-builder", json={"name": "Renamed frozen builder"})
        return run_id, tuple(refusals)

    async def exercise_case(
        self, entry: dict[str, Any], run_id: str, *, expected_pass: bool
    ) -> dict[str, Any]:
        """Run one case to its end and make its protected verdict durable."""
        client = self.client
        await self.start(run_id)
        try:
            await asyncio.wait_for(
                asyncio.shield(self._outcomes[run_id]), timeout=CASE_HANG_GUARD_SECONDS
            )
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
        async with asyncio.timeout(CASE_HANG_GUARD_SECONDS):
            while True:
                detail = (await client.get(f"/api/runs/{run_id}")).json()
                if detail["status"] in {"completed", "paused", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.05)
        for executor in self._executors.get(run_id, ()):
            await executor.wait_for_all(timeout_seconds=10)
        pending = await client.get(f"/api/runs/reliable-plan-evaluation/results/{run_id}")
        if pending.status_code != 409:
            raise ValueError("unrecorded verdict was not pending: " + pending.text)
        if self.registry.has_run_owners(run_id):
            raise ValueError("frozen API probe left an execution owner")
        recorded = await client.post(
            f"/api/runs/reliable-plan-evaluation/results/{run_id}/record", json={}
        )
        if recorded.status_code != 200 or recorded.json()["verdict"]["passed"] is not expected_pass:
            raise ValueError("terminal case verdict could not advance batch: " + recorded.text)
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

    async def cancel_and_settle(self, run_id: str) -> dict[str, Any]:
        """Cancel one held real worker and verify its durable resources."""
        if not self.registry.has_run_owners(run_id):
            raise ValueError("held evaluation worker has no active owner")
        response = await self.client.post(f"/api/runs/{run_id}/cancel", json={})
        if response.status_code != 202:
            raise ValueError("cancel request refused: " + response.text)
        detail: dict[str, Any]
        async with asyncio.timeout(CASE_HANG_GUARD_SECONDS):
            while True:
                detail = (await self.client.get(f"/api/runs/{run_id}")).json()
                if detail["status"] == "cancelled" and not self.registry.has_run_owners(run_id):
                    break
                await asyncio.sleep(0.05)
        for executor in self._executors.get(run_id, ()):
            await executor.wait_for_all(timeout_seconds=10)
        async with self.sessions() as session:
            projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
            violations = await inspect_execution_resource_settlement(
                session, run_id=run_id, projection=projection
            )
        if violations:
            raise ValueError(
                "cancelled batch retained unsettled resources: " + "; ".join(violations)
            )
        outcome = self._outcomes[run_id]
        if outcome.done() and not outcome.cancelled():
            outcome.exception()
        return detail

    async def cancel_beside(self, cancelled: str, surviving: str) -> dict[str, Any]:
        """Cancel one of two held workers; the other batch keeps its owner."""
        await self.held_worker(cancelled)
        await self.held_worker(surviving)
        if not (
            self.registry.has_run_owners(surviving) and self.registry.has_run_owners(cancelled)
        ):
            raise ValueError("independent evaluation workers were not owned together")
        detail = await self.cancel_and_settle(cancelled)
        if not self.registry.has_run_owners(surviving):
            raise ValueError("cancelling one batch released the other batch's owner")
        return detail

    async def batch_results(self, bundle: dict[str, Any]) -> dict[str, Any]:
        response = await self.client.get(
            f"/api/runs/reliable-plan-evaluation/batches/{bundle['batch']['reference']}/results"
        )
        results: dict[str, Any] = response.json()
        return results

    async def record_cancelled_batch(self, run_id: str, bundle: dict[str, Any]) -> dict[str, Any]:
        """A cancelled case has a failed verdict, which stops its batch."""
        recorded = await self.client.post(
            f"/api/runs/reliable-plan-evaluation/results/{run_id}/record", json={}
        )
        if recorded.status_code != 200 or recorded.json()["verdict"]["passed"]:
            raise ValueError(
                "quiesced unexpected cancellation did not record failed verdict: " + recorded.text
            )
        result = await self.batch_results(bundle)
        if result["status"] != "failed" or result["stop"] is None:
            raise ValueError("safely quiesced cancellation did not latch batch stop")
        return result

    async def require_released_replacement(self, run_id: str) -> None:
        """A runtime built after the release must never hold its worker again."""
        replacement = self._build_factory(run_id, self._factories[run_id][0].fixture)
        if (
            replacement.hold_for_cancel is not self._held[run_id]
            or replacement.release_worker is not self._released[run_id]
            or not replacement.release_worker.is_set()
        ):
            raise ValueError("replacement runtime lost its released worker gate")
        await replacement.release_worker.wait()

    async def refused_start_after_restart(self, run_id: str) -> int:
        """A new server process still refuses the stopped batch's next case."""
        from orchestrator.api import create_app

        restarted = create_app(
            db_path=str(self.root / "probe.db"), routine_dirs=[], global_config=self.global_config
        )
        await init_db(restarted.state.engine)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=restarted), base_url="http://restarted"
            ) as fresh:
                refused = await fresh.post(f"/api/runs/{run_id}/start", json={})
                if refused.status_code != 422:
                    raise ValueError("server replacement erased the durable batch stop")
                return refused.status_code
        finally:
            await restarted.state.engine.dispose()

    async def write(self, name: str, value: Any, *, sort_keys: bool = False) -> None:
        await asyncio.to_thread(
            (self.root / name).write_text,
            json.dumps(value, sort_keys=sort_keys, indent=2) + "\n",
            encoding="utf-8",
        )


@asynccontextmanager
async def frozen_evaluation_bench(
    root: Path, *, qualifier: Callable[..., Awaitable[Any]]
) -> AsyncGenerator[FrozenEvaluationBench]:
    """Open a bench in a fresh workspace.

    ``qualifier`` supplies the decision-v1 qualification that preflight needs.
    """
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if (root / "probe.db").exists():
        raise ValueError("frozen evaluation probe requires a fresh workspace")
    (root / "repos").mkdir()
    bench = FrozenEvaluationBench(root, qualifier)
    try:
        await bench.open()
        yield bench
    finally:
        await bench.close()


async def run_frozen_evaluation_api_probe(root: Path) -> FrozenEvaluationProbeResult:
    """Prepare, preflight, create, start and independently inspect all five cases."""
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

    async with frozen_evaluation_bench(root, qualifier=qualification_once) as bench:
        prepared = await bench.preflight()
        await bench.write("prepared-bundle.json", prepared, sort_keys=True)
        created_runs: dict[str, str] = {}
        out_of_order = prepared["case_requests"][1]
        out_of_order_run = await bench.create(out_of_order, "out-of-order draft preparation")
        created_runs[out_of_order["case_id"]] = out_of_order_run
        refusals = [
            await bench.refused_start(out_of_order_run, "out-of-order model start was not refused")
        ]
        # Exercise all instruction-identity counterexamples before any
        # other batch starts. Each batch binds these same Agent identities.
        first_entry = prepared["case_requests"][0]
        first_run_id, changed_refusals = await bench.refuse_changed_instructions(first_entry)
        created_runs[first_entry["case_id"]] = first_run_id
        refusals.extend(changed_refusals)

        # The first worker can begin while independent batch authority is
        # prepared, but must wait at its real execution barrier until the
        # cancellation chain proves that its peer is also owned.
        bench.hold_worker(first_run_id)
        cases: list[dict[str, Any]] = []

        async def prepare_secondary_batches() -> tuple[dict[str, Any], dict[str, Any], str]:
            stopped_batch = await bench.preflight("adversarial batch")
            cancelled_batch = await bench.preflight("cancelled batch")
            references = {
                bundle["batch"]["reference"]
                for bundle in (prepared, stopped_batch, cancelled_batch)
            }
            if len(references) != 3:
                raise ValueError("independent batches did not receive distinct authority")
            cancelled_run_id = await bench.create(
                cancelled_batch["case_requests"][0], "cancelled case creation"
            )
            bench.hold_worker(cancelled_run_id)
            return stopped_batch, cancelled_batch, cancelled_run_id

        async def successful_batch() -> dict[str, Any]:
            for entry in prepared["case_requests"]:
                run_id = created_runs.get(entry["case_id"]) or await bench.create(entry)
                # The case verdict must be durable before the next case starts.
                cases.append(await bench.exercise_case(entry, run_id, expected_pass=True))
                await bench.write("case-results.json", cases, sort_keys=True)
            result = await bench.batch_results(prepared)
            if result["status"] != "passed" or not result["complete"]:
                raise ValueError("five independent verdicts did not complete the fixed batch")
            return result

        async def adversarial_batch() -> tuple[str, list[int], _PostStopAdmissionEvidence]:
            # Skip the frozen correction stimulus, so correct final bytes
            # alone cannot satisfy the causal oracle or admit the next case.
            for index, entry in enumerate(stopped_batch["case_requests"][:3]):
                run_id = await bench.create(entry, "adversarial case creation")
                if index == 2:
                    bench.skip_fault_runs.add(run_id)
                outcome = await bench.exercise_case(entry, run_id, expected_pass=index != 2)
                if index == 2 and outcome["status"] != "completed":
                    raise ValueError(
                        "false-acceptance counterexample did not complete its wrong protocol"
                    )
            next_run_id = await bench.create(
                stopped_batch["case_requests"][3], "stopped-case draft creation"
            )
            refused = await bench.refused_start(
                next_run_id, "failed oracle did not stop later model admission"
            )
            result = await bench.batch_results(stopped_batch)
            if result["status"] != "failed" or result["stop"] is None:
                raise ValueError("failed protected verdict did not persist a batch stop")
            await bench.write("stopped-batch.json", result)
            # A durable stop must not poison admission to a newly issued,
            # independent batch. This preflight happens only after the
            # failed verdict and its stop have both been read back.
            post_stop_batch = await bench.preflight("post-stop batch")
            post_stop_reference = post_stop_batch["batch"]["reference"]
            if post_stop_reference in {
                bundle["batch"]["reference"]
                for bundle in (prepared, stopped_batch, cancelled_batch)
            }:
                raise ValueError("post-stop batch reused prior batch authority")
            post_stop_run_id = await bench.create(
                post_stop_batch["case_requests"][0], "post-stop case creation"
            )
            bench.hold_worker(post_stop_run_id)
            await bench.start(post_stop_run_id, "post-stop independent start")
            await bench.held_worker(post_stop_run_id)
            await bench.cancel_and_settle(post_stop_run_id)
            await bench.write(
                "post-stop-batch.json",
                await bench.record_cancelled_batch(post_stop_run_id, post_stop_batch),
            )
            return (
                next_run_id,
                [refused],
                _PostStopAdmissionEvidence(
                    batch_reference=post_stop_reference,
                    run_id=post_stop_run_id,
                    durably_settled=True,
                ),
            )

        async def cancelled_batch_case() -> tuple[dict[str, Any], _CrossBatchIsolationEvidence]:
            try:
                await bench.start(cancelled_run_id, "cancelled case start")
                detail = await bench.cancel_beside(cancelled_run_id, first_run_id)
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
                bench.release_worker(first_run_id)
            await bench.write(
                "cancelled-batch.json",
                await bench.record_cancelled_batch(cancelled_run_id, cancelled_batch),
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
                    bench.release_worker(first_run_id)
                    raise
        except BaseExceptionGroup as errors:
            if len(errors.exceptions) == 1:
                raise errors.exceptions[0] from errors
            raise
        finally:
            # A preflight failure can abort the TaskGroup before the
            # cancellation chain exists, so that chain's finally block is
            # not sufficient to release the first worker during cleanup.
            bench.release_worker(first_run_id)
        batch_result = successful_task.result()
        next_run_id, stop_refusals, post_stop_admission = adversarial_task.result()
        cancelled_detail, cross_batch_isolation = cancelled_task.result()
        await bench.require_released_replacement(first_run_id)
        cross_batch_isolation = cross_batch_isolation.model_copy(
            update={"replacement_factory_released": True}
        )
        await bench.stop_consumer()
        stop_refusals.append(await bench.refused_start_after_restart(next_run_id))
        return FrozenEvaluationProbeResult(
            workspace=str(bench.root),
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
