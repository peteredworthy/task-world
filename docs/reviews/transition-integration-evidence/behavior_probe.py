import asyncio
import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from httpx import ASGITransport, AsyncClient
from orchestrator.api import create_app
from orchestrator.config import AgentRunnerType, ChecklistStatus, Priority, TaskStatus
from orchestrator.db import create_engine, create_session_factory, init_db, SqliteEventStore
from orchestrator.state import Run, StepState, TaskState, ChecklistItem, Attempt
from orchestrator.workflow import WorkflowService, SignalConsumer
import orchestrator


async def make_service(session):
    return WorkflowService(session)


def verify_run():
    now = datetime(2026, 9, 26, tzinfo=UTC)
    return Run(
        id="proof",
        repo_name="disposable",
        execution_mode="legacy",
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        steps=[
            StepState(
                id="step",
                config_id="s",
                tasks=[
                    TaskState(
                        id="task",
                        config_id="t",
                        status=TaskStatus.VERIFYING,
                        current_attempt=1,
                        max_attempts=1,
                        attempts=[Attempt(id="a", attempt_num=1, started_at=now)],
                        checklist=[
                            ChecklistItem(
                                req_id="r",
                                desc="required",
                                priority=Priority.CRITICAL,
                                status=ChecklistStatus.DONE,
                                grade="A",
                            )
                        ],
                    )
                ],
            )
        ],
    )


def task_config(id):
    return {"id": id, "title": id, "task_context": id}


def step_config(id, task):
    return {"id": id, "title": id, "tasks": [task_config(task)]}


async def progression(kind):
    with tempfile.TemporaryDirectory() as d:
        path = Path(d)
        engine = create_engine(str(path / "db"))
        await init_db(engine)
        sessions = create_session_factory(engine)
        try:
            run = verify_run()
            if kind == "forward":
                run.steps.extend(
                    [
                        StepState(
                            id="middle",
                            config_id="middle",
                            tasks=[TaskState(id="midtask", config_id="midtask")],
                        ),
                        StepState(
                            id="last",
                            config_id="last",
                            tasks=[TaskState(id="lasttask", config_id="lasttask")],
                        ),
                    ]
                )
                run.routine_embedded = {
                    "id": "r",
                    "name": "r",
                    "steps": [
                        {**step_config("s", "t"), "transitions": {"on_complete": "last"}},
                        step_config("middle", "midtask"),
                        step_config("last", "lasttask"),
                    ],
                }
            else:
                (path / "CONFLICTS.md").write_text("- [ ] unresolved conflict\n")
                run.worktree_path = str(path)
                run.current_step_index = 1
                run.steps.insert(
                    0,
                    StepState(
                        id="first",
                        config_id="first",
                        completed=True,
                        tasks=[
                            TaskState(
                                id="previous", config_id="previous", status=TaskStatus.COMPLETED
                            )
                        ],
                    ),
                )
                run.routine_embedded = {
                    "id": "r",
                    "name": "r",
                    "steps": [
                        step_config("first", "previous"),
                        {
                            **step_config("s", "t"),
                            "transitions": {
                                "on_condition": [
                                    {
                                        "condition": "has_unresolved_conflicts",
                                        "target": "first",
                                        "max_iterations": 3,
                                    }
                                ]
                            },
                        },
                    ],
                }
            async with sessions() as s:
                service = WorkflowService(s)
                await service.create_run(run)
                await service.apply_start_run(run.id)
                await service.complete_verification(run.id, "task")
                result = await service.get_run(run.id)
                events = await SqliteEventStore(s).get_stream(run.id)
                return {
                    "status": result.status.value,
                    "index": result.current_step_index,
                    "task_statuses": [[t.status.value for t in st.tasks] for st in result.steps],
                    "events": [
                        e.event_type
                        for e in events
                        if e.event_type.startswith(("step_", "run_step"))
                    ],
                }
        finally:
            await engine.dispose()


async def rest_case(kind):
    with tempfile.TemporaryDirectory() as d:
        app = create_app(db_path=str(Path(d) / "db"))
        await init_db(app.state.engine)
        sessions = app.state.session_factory
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                st = step_config("s", "t")
                if kind == "repeat":
                    st["condition"] = {"repeat_for": "item in context.items"}
                if kind == "approval":
                    st["gate"] = {"type": "human_approval", "require_comment": True}
                if kind == "manual_skip":
                    st["condition"] = {"when": "manual"}
                created = await client.post(
                    "/api/runs",
                    json={
                        "execution_mode": "legacy",
                        "agent_runner_type": "cli_subprocess",
                        "repo_name": "disposable",
                        "branch": "main",
                        "config": {"items": ["one", "two"]},
                        "routine_embedded": {"id": "r", "name": "r", "steps": [st]},
                    },
                )
                created.raise_for_status()
                r = created.json()
                rid = r["id"]
                sid = r["steps"][0]["id"]
                tid = r["steps"][0]["tasks"][0]["id"]
                started = await client.post(f"/api/runs/{rid}/start")
                started.raise_for_status()
                await SignalConsumer(sessions, make_service)._process_run(rid)
                if kind == "repeat":
                    now = (await client.get(f"/api/runs/{rid}")).json()
                    task_start = await client.post(f"/api/runs/{rid}/tasks/{tid}/start")
                    return {
                        "steps": len(now["steps"]),
                        "original_task_start": task_start.status_code,
                        "status": now["status"],
                    }
                async with sessions() as session:
                    service = WorkflowService(session)
                    await service.apply_pause_run(
                        rid,
                        reason="awaiting_approval"
                        if kind == "approval"
                        else "manual_gate"
                        if kind == "manual_skip"
                        else "awaiting_user_input",
                    )
                    if kind == "clarification":
                        await service.enqueue_clarification_resume(rid)
                if kind == "approval":
                    approved = await client.post(
                        f"/api/runs/{rid}/steps/{sid}/approve",
                        json={"approved_by": "operator", "comment": "approved"},
                    )
                    approved.raise_for_status()
                if kind == "manual_skip":
                    skipped = await client.post(f"/api/runs/{rid}/steps/{sid}/skip")
                    skipped.raise_for_status()
                    async with sessions() as session:
                        events = await SqliteEventStore(session).get_stream(rid)
                        queued = [
                            json.loads(e.payload).get("signal_type")
                            for e in events
                            if e.event_type == "signal_enqueued"
                        ]
                    return {"status": skipped.json()["status"], "signals": queued}
                async with sessions() as session:
                    await WorkflowService(session).apply_pause_run(
                        rid, reason="manual_pause", error_detail="operator intervened"
                    )
                await SignalConsumer(sessions, make_service)._process_run(rid)
                now = (await client.get(f"/api/runs/{rid}")).json()
                return {
                    "status": now["status"],
                    "pause_reason": now["pause_reason"],
                    "last_error": now["last_error"],
                }
        finally:
            await app.state.engine.dispose()


async def main():
    print(json.dumps({"source": str(orchestrator.__file__)}), flush=True)
    for name, fn in [
        ("repeat", lambda: rest_case("repeat")),
        ("forward", lambda: progression("forward")),
        ("artifact_backward", lambda: progression("artifact")),
        ("clarification_intervention", lambda: rest_case("clarification")),
        ("approval_intervention", lambda: rest_case("approval")),
        ("manual_skip", lambda: rest_case("manual_skip")),
    ]:
        result = await fn()
        print(json.dumps({"case": name, "result": result}), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
