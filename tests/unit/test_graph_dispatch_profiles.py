"""Ordinary graph construction resolves only the selected runner's defaults."""

from typing import Any

import pytest
from pydantic import ValidationError

from orchestrator.config import AgentRunnerType, ModelProfile, RoutineConfig, StepConfig, TaskConfig
from orchestrator.graph import NodeCreatedPayload
from orchestrator.graph_runtime import GraphDispatchContext, StaticGraphAgentFactory
from orchestrator.graph_runtime.dispatch import _graph_agent_id
from orchestrator.runners import AgentConfigError, AgentRunner, create_agent_runner


@pytest.mark.parametrize(
    ("profile", "defaults", "fallback", "expected"),
    [
        (ModelProfile.DESIGNER, {"designer": "profile-model"}, "base", "profile-model"),
        (ModelProfile.ARCHITECT, {"architect": "architect-model"}, None, "architect-model"),
        (ModelProfile.CODER, {"architect": "other-profile"}, "base", "base"),
        (ModelProfile.CODER, {}, None, None),
        (None, {"coder": "unused"}, "base", "base"),
    ],
)
def test_profile_defaults_then_runner_fallback_without_changing_runner(
    profile: ModelProfile | None,
    defaults: dict[str, str],
    fallback: str | None,
    expected: str | None,
) -> None:
    observed: list[tuple[AgentRunnerType, dict[str, Any]]] = []

    def build(
        agent_runner_type: AgentRunnerType,
        agent_runner_config: dict[str, Any],
        *,
        run_id: str,
        phase: str,
    ) -> AgentRunner:
        observed.append((agent_runner_type, agent_runner_config))
        return create_agent_runner(
            agent_runner_type, agent_runner_config, run_id=run_id, phase=phase
        )

    supplied = {"model": fallback} if fallback else {}
    factory = StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER, supplied, runner_builder=build)
    context = GraphDispatchContext(
        run_id="run",
        node_id="node",
        node_kind="worker",
        node_payload={},
        requirements=[],
        worktree_path="/tmp",
        lease_id="lease",
        lease_generation=1,
        execution_id="execution",
        base_snapshot_id="snapshot",
        dispatch_event_id="event",
        effective_profile=profile,
        model_profile_defaults={
            "codex_server": defaults,
            "cli_subprocess": {
                "coder": "wrong-runner",
                "designer": "wrong-runner",
                "architect": "wrong-runner",
            },
        },
    )
    factory.create_runner(context)
    assert observed == [(AgentRunnerType.CODEX_SERVER, {"model": expected} if expected else {})]
    assert supplied == ({"model": fallback} if fallback else {})


@pytest.mark.parametrize("invalid", ["", " ", "../agent", "agent/name", 123])
def test_explicit_malformed_graph_binding_never_falls_back(invalid: object) -> None:
    with pytest.raises(AgentConfigError, match="stable Agent ID"):
        _graph_agent_id("worker", {"builder_agent": invalid})


@pytest.mark.parametrize("level", ["routine", "step", "task", "node"])
def test_agent_id_validation_at_each_authoring_boundary(level: str) -> None:
    with pytest.raises(ValidationError) as error:
        if level == "routine":
            RoutineConfig.model_validate(
                {"id": "r", "name": "Routine", "steps": [], "builder_agent": "../bad"}
            )
        elif level == "step":
            StepConfig.model_validate({"id": "s", "title": "Step", "builder_agent": "../bad"})
        elif level == "task":
            TaskConfig.model_validate({"id": "t", "title": "Task", "verifier_agent": "../bad"})
        else:
            NodeCreatedPayload.model_validate(
                {"node_id": "n", "kind": "worker", "state": "planned", "builder_agent": "../bad"}
            )
    assert any(
        item["loc"][-1] in {"builder_agent", "verifier_agent"} for item in error.value.errors()
    )
