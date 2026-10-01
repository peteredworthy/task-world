"""Reproduce Agent-name hydration before and after a real AgentService rename.

Run from the repository root with:
  UV_CACHE_DIR=/private/tmp/task-world-uv-cache uv run python docs/reviews/architecture-recovery-2026-10-01/analysis/probe_agent_binding.py

The probe uses a temporary-root FastAPI app with a disposable on-disk SQLite
database, the public AgentService, the production graph routine compiler, and
the public production prompt/model resolution helpers. It does not inspect the
live DB or start a runner/model transport.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from orchestrator.api import create_app
from orchestrator.config import (
    GlobalConfig,
    ModelProfile,
    PathsConfig,
    RoutineConfig,
    StepConfig,
    TaskConfig,
)
from orchestrator.db import init_db
from orchestrator.graph import FakeClock, SequentialIdGenerator, compile_routine
from orchestrator.runners import (
    AgentService,
    get_agent_system_prompt,
    resolve_model_for_profile,
)
from orchestrator.graph_runtime import seed_run


async def main() -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="agent-binding-probe-") as temporary:
        artifact_root = Path(temporary)
        database_path = artifact_root / "agents.sqlite3"
        global_config = GlobalConfig(
            paths=PathsConfig(
                repos_dir=str(artifact_root / "repos"),
                worktrees_dir=str(artifact_root / "worktrees"),
            )
        )
        app = create_app(
            db_path=str(database_path),
            routine_dirs=[],
            auth_disabled=True,
            global_config=global_config,
            artifact_project_root=artifact_root,
        )
        await init_db(app.state.engine)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://probe") as api:
            created_response = await api.post(
                "/api/agents",
                json={
                    "name": "DesignAgent",
                    "system_prompt": "SYSTEM PROMPT: design agent original",
                    "default_prompt": "DEFAULT PROMPT: design agent",
                    "model_profile": "designer",
                },
            )
            if created_response.status_code != 201:
                raise AssertionError(
                    f"POST /api/agents failed: {created_response.status_code} "
                    f"{created_response.text}"
                )
            created_json = created_response.json()
            agent_id = str(created_json["id"])

            routine = RoutineConfig(
                id="rename-probe",
                name="Rename probe",
                steps=[
                    StepConfig(
                        id="implement",
                        title="Implement",
                        tasks=[
                            TaskConfig(
                                id="task-a",
                                title="Compile configured agent binding",
                                builder_agent="DesignAgent",
                                profile=ModelProfile.ARCHITECT,
                            )
                        ],
                    )
                ],
            )
            compiled = compile_routine(
                routine,
                FakeClock(),
                SequentialIdGenerator(),
                run_id="run-rename-probe",
            )
            worker_payload = next(
                event.payload
                for event in compiled
                if event.event_type == "node_created"
                and event.payload.get("kind") == "worker"
            )
            captured_name = str(worker_payload["builder_agent"])
            compiled_profile = worker_payload.get("profile")
            async with app.state.session_factory() as session:
                before_prompt_by_binding = await get_agent_system_prompt(session, captured_name)
                profile_before = (await AgentService(session).get_agent(agent_id)).model_profile.value
            model_for_task_profile_before = resolve_model_for_profile(
                ModelProfile(str(compiled_profile)),
                {"architect": "runner-model-for-architect", "designer": "runner-model-for-designer"},
                fallback_model="runner-built-in-default",
            )

            updated_response = await api.put(
                f"/api/agents/{agent_id}", json={"name": "RenamedDesignAgent"}
            )
            if updated_response.status_code != 200:
                raise AssertionError(
                    f"PUT /api/agents/{agent_id} failed: {updated_response.status_code} "
                    f"{updated_response.text}"
                )
            updated_json = updated_response.json()
            async with app.state.session_factory() as session:
                service = AgentService(session)
                profile_after = (await service.get_agent(agent_id)).model_profile.value
                after_prompt_by_captured_binding = await get_agent_system_prompt(
                    session, captured_name
                )
                after_prompt_by_new_name = await get_agent_system_prompt(
                    session, str(updated_json["name"])
                )
            model_for_task_profile_after = resolve_model_for_profile(
                ModelProfile(str(compiled_profile)),
                {"architect": "runner-model-for-architect", "designer": "runner-model-for-designer"},
                fallback_model="runner-built-in-default",
            )

            slash_routine = RoutineConfig(
                id="slash-identity-probe",
                name="Slash identity probe",
                steps=[
                    StepConfig(
                        id="a/b",
                        title="Slash step",
                        tasks=[TaskConfig(id="c", title="First distinct owner")],
                    ),
                    StepConfig(
                        id="a",
                        title="Plain step",
                        tasks=[TaskConfig(id="b/c", title="Second distinct owner")],
                    ),
                ],
            )
            slash_events = compile_routine(
                slash_routine,
                FakeClock(),
                SequentialIdGenerator(),
                run_id="run-slash-probe",
            )
            slash_owners = [
                {
                    "node_id": event.payload["node_id"],
                    "step_id": event.payload["step_id"],
                    "task_id": event.payload["task_id"],
                    "task_region_id": event.payload["task_region_id"],
                }
                for event in slash_events
                if event.event_type == "node_created"
                and event.payload.get("kind") == "worker"
            ]

            duplicate_task_routine = RoutineConfig(
                id="duplicate-task-probe",
                name="Duplicate task probe",
                steps=[
                    StepConfig(
                        id="s",
                        title="Repeated task IDs",
                        tasks=[
                            TaskConfig(id="dup", title="First"),
                            TaskConfig(id="dup", title="Second"),
                        ],
                    )
                ],
            )
            duplicate_task_events = compile_routine(
                duplicate_task_routine,
                FakeClock(),
                SequentialIdGenerator(),
                run_id="run-duplicate-task-probe",
            )
            duplicate_task_owners = [
                {
                    "node_id": event.payload["node_id"],
                    "step_id": event.payload["step_id"],
                    "task_id": event.payload["task_id"],
                    "task_region_id": event.payload["task_region_id"],
                }
                for event in duplicate_task_events
                if event.event_type == "node_created"
                and event.payload.get("kind") == "worker"
            ]
            seeded_slash = await seed_run(
                app.state.session_factory,
                slash_routine,
                run_id="run-slash-seeded",
                clock=FakeClock(),
                id_gen=SequentialIdGenerator(),
            )
            seeded_duplicate_tasks = await seed_run(
                app.state.session_factory,
                duplicate_task_routine,
                run_id="run-duplicate-task-seeded",
                clock=FakeClock(),
                id_gen=SequentialIdGenerator(),
            )
        await app.state.engine.dispose()
        checks = {
            "actual_api_post_succeeded": created_json["id"] == agent_id,
            "actual_api_put_succeeded": updated_json["id"] == agent_id,
            "same_database_id": created_json["id"] == updated_json["id"],
            "compiled_name_unchanged_after_row_rename": captured_name == "DesignAgent",
            "prompt_present_before": before_prompt_by_binding is not None,
            "old_name_prompt_missing_after": after_prompt_by_captured_binding is None,
            "new_name_retrieves_original_prompt": after_prompt_by_new_name
            == "SYSTEM PROMPT: design agent original",
            "agent_model_profile_preserved": profile_before == profile_after == "designer",
            "task_profile_drives_helper_result": (
                compiled_profile == "architect"
                and model_for_task_profile_before
                == model_for_task_profile_after
                == "runner-model-for-architect"
            ),
            "slash_tuple_collision_reaches_compile": (
                len(slash_owners) == 2
                and (slash_owners[0]["step_id"], slash_owners[0]["task_id"])
                != (slash_owners[1]["step_id"], slash_owners[1]["task_id"])
                and slash_owners[0]["task_region_id"] == slash_owners[1]["task_region_id"]
                == "a/b/c"
            ),
            "duplicate_task_id_reaches_compile": (
                len(duplicate_task_owners) == 2
                and duplicate_task_owners[0]["task_region_id"]
                == duplicate_task_owners[1]["task_region_id"]
                == "s/dup"
            ),
            "slash_collision_accepted_by_graph_controller_seed": (
                seeded_slash.projection_position > 0
                and len(seeded_slash.events) > 0
            ),
            "duplicate_task_id_accepted_by_graph_controller_seed": (
                seeded_duplicate_tasks.projection_position > 0
                and len(seeded_duplicate_tasks.events) > 0
            ),
        }
        if not all(checks.values()):
            raise AssertionError(f"Agent rename probe failed: {checks}")
        return {
            "database": "temporary on-disk SQLite; disposed after probe",
            "agent": {
                "stable_id_before": created_json["id"],
                "stable_id_after": updated_json["id"],
                "name_before": created_json["name"],
                "name_after": updated_json["name"],
                "model_profile_before": profile_before,
                "model_profile_after": profile_after,
            },
            "compiled_graph_node": {
                "node_id": worker_payload["node_id"],
                "task_region_id": worker_payload["task_region_id"],
                "captured_builder_agent_name": captured_name,
                "task_profile": compiled_profile,
                "agent_model_profile_is_serialized": "model_profile" in worker_payload,
            },
            "prompt_hydration": {
                "before_rename_lookup_by_captured_name": before_prompt_by_binding,
                "after_rename_lookup_by_captured_name": after_prompt_by_captured_binding,
                "after_rename_lookup_by_new_name": after_prompt_by_new_name,
                "dispatch_effect": (
                    "the compiled node retains DesignAgent; after rename that lookup returns None, "
                    "and production GraphAgentFactory prefixes the configured system prompt only "
                    "when agent_system_prompt is truthy"
                ),
                "missing_name_behavior": "get_agent_system_prompt logs a warning and returns None; production dispatch adds no configured system prompt when the value is None, while continuing prompt construction",
                "resolver": "get_agent_system_prompt(session, agent_name); no resolve_agent_prompt_config symbol exists in inspected source",
            },
            "model_resolution": {
                "agent_row_model_profile_before": profile_before,
                "agent_row_model_profile_after": profile_after,
                "compiled_task_profile_before_and_after": compiled_profile,
                "runner_model_selected_before": model_for_task_profile_before,
                "runner_model_selected_after": model_for_task_profile_after,
                "interpretation": (
                    "the AgentService rename preserves the row's model_profile; graph compilation "
                    "serializes TaskConfig.profile, not AgentConfigModel.model_profile. The runner "
                    "profile helper resolves that task profile against runner defaults, so rename "
                    "does not change this selected model. No production call site for the helper "
                    "was found in the inspected source, so this records helper semantics rather "
                    "than claiming end-to-end runner model selection"
                ),
                "resolver": "resolve_model_for_profile(task_profile, runner_profile_defaults, fallback_model)",
            },
            "task_region_collision_probe": {
                "distinct_slash_delimited_owners": slash_owners,
                "same_step_duplicate_task_id_owners": duplicate_task_owners,
                "graph_controller_seed": {
                    "slash_collision_accepted": checks[
                        "slash_collision_accepted_by_graph_controller_seed"
                    ],
                    "projection_position": seeded_slash.projection_position,
                    "accepted_event_count": len(seeded_slash.events),
                },
                "duplicate_task_id_seed": {
                    "accepted": checks[
                        "duplicate_task_id_accepted_by_graph_controller_seed"
                    ],
                    "projection_position": seeded_duplicate_tasks.projection_position,
                    "accepted_event_count": len(seeded_duplicate_tasks.events),
                },
                "observed": "both RoutineConfig validation, compile_routine, and GraphController seeding accept the ambiguous owners; worker node IDs differ, but task_region_id collides",
                "downstream_effect": "region-keyed task state and useTask's region filter cannot distinguish the colliding task owners; the inspected UI owner ambiguity check compares the already-collided region strings",
            },
            "checks": checks,
        }


if __name__ == "__main__":
    result = asyncio.run(main())
    artifact = Path(__file__).with_name("agent-binding-probe.json")
    artifact.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
