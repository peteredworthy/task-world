"""Run management commands."""

import asyncio
import json
import os
import signal
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import click
import httpx
import websockets
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config import (
    AgentRunnerType,
    RoutineSource,
    RunStatus,
    is_selectable_agent_runner_type,
)
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.db import RunRepository
from orchestrator.config import discover_routines
from orchestrator.state.factory import create_run_from_routine
from orchestrator.graph import validate_graph_routine
from orchestrator.graph_runtime import GraphRunLifecycleService, read_graph_lifecycle_view
from orchestrator.workflow.service import WorkflowService

from orchestrator.cli.approve import approve_command


@asynccontextmanager
async def _open_session(db_path: str) -> AsyncGenerator[AsyncSession, None]:
    """Open the database and close it on every exit, or its WAL files stay behind."""
    engine = create_engine(db_path)
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            yield session
    finally:
        await engine.dispose()


@click.group()
def runs() -> None:
    """Manage runs."""
    pass


# Register the approve command
runs.add_command(approve_command)


@runs.command("list")
@click.option("--repo", "-r", help="Filter by repository name")
@click.option("--status", "-s", help="Filter by status")
@click.pass_context
def list_runs(ctx: click.Context, repo: str | None, status: str | None) -> None:
    """List runs."""

    async def _list() -> None:
        db_path = ctx.obj["db"]
        as_json = ctx.obj["json"]

        async with _open_session(db_path) as session:
            repository = RunRepository(session)

            if status and status not in {value.value for value in RunStatus} | {
                "finalizing",
                "finalization_failed",
                "blocked",
            }:
                click.echo(f"Error: Invalid status '{status}'", err=True)
                sys.exit(1)

            if repo:
                runs_list = await repository.list_by_repo(repo)
            else:
                runs_list = await repository.list_all()

            run_statuses = {
                run.id: (await read_graph_lifecycle_view(session, run.id)).status
                for run in runs_list
            }
            if status:
                runs_list = [run for run in runs_list if run_statuses[run.id] == status]

        if as_json:
            # Serialize to JSON
            result = [
                {
                    "id": run.id,
                    "routine_id": run.routine_id,
                    "repo_name": run.repo_name,
                    "status": run_statuses[run.id],
                    "created_at": run.created_at.isoformat() if run.created_at else None,
                    "started_at": run.started_at.isoformat() if run.started_at else None,
                    "completed_at": run.completed_at.isoformat() if run.completed_at else None,
                }
                for run in runs_list
            ]
            click.echo(json.dumps(result, indent=2))
        else:
            # Human-readable output
            if not runs_list:
                click.echo("No runs found.")
                return

            for run in runs_list:
                status_str = run_statuses[run.id]
                click.echo(
                    f"{run.id} | {run.routine_id or '<embedded>'} | {status_str} | {run.repo_name}"
                )

    asyncio.run(_list())


def _online(ctx: click.Context, url: str | None) -> bool:
    explicit_db = (
        ctx.find_root().get_parameter_source("db") == click.core.ParameterSource.COMMANDLINE
    )
    if explicit_db and url:
        raise click.UsageError("Choose --db for offline runs or --url for the server.")
    return not explicit_db


def _run_api(url: str | None, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    token = os.getenv("ORCHESTRATOR_API_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    base = url or "http://127.0.0.1:8000"
    try:
        with httpx.Client(base_url=base, headers=headers, trust_env=False, timeout=180) as client:
            response = client.get(path) if body is None else client.post(path, json=body)
            if response.is_error:
                raise click.ClickException(f"HTTP {response.status_code} {response.text}")
            return response.json()
    except httpx.HTTPError as exc:
        raise click.ClickException(f"Run API unavailable at {base}: {exc}") from exc


def _options(raw: str, flags: tuple[str, ...], fields: dict[str, str]) -> dict[str, Any]:
    try:
        supplied = json.loads(raw)
        if not isinstance(supplied, dict):
            raise ValueError("expected a JSON object")
        result = cast(dict[str, Any], supplied)
        for flag in flags:
            key, equals, value = flag.partition("=")
            if not key or not equals or key in result:
                raise ValueError(f"expected one key=value per field ({key})")
            result[key] = (
                json.loads(value) if fields.get(key) in {"integer", "number", "boolean"} else value
            )
        return result
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from exc


@runs.command("create")
@click.argument("routine_id")
@click.option(
    "--url", envvar="ORCHESTRATOR_URL", help="API base URL, defaults to http://127.0.0.1:8000"
)
@click.option("--config-json", default="{}", help="Typed launch parameters as a JSON object")
@click.option("--agent-config-json", default="{}", help="Typed runner settings as a JSON object")
@click.option("--qualification-reference", help="Single-use server qualification reference")
@click.option(
    "--qualify", is_flag=True, help="Request a coding-v1 qualification for this exact launch."
)
@click.option("--repo", "-r", required=True, help="Repository name in repos directory")
@click.option("--branch", "-b", required=True, help="Branch to base worktree on")
@click.option("--config", "-c", multiple=True, help="Config key=value pairs")
@click.option(
    "--agent-runner",
    "--agent",
    "-a",
    "agent",
    help="Agent runner type (openhands_local, cli_subprocess, codex_server, etc.)",
)
@click.option(
    "--agent-runner-config",
    "--agent-config",
    "-ac",
    multiple=True,
    help="Agent runner config key=value pairs",
)
@click.pass_context
def create_run(
    ctx: click.Context,
    routine_id: str,
    repo: str,
    branch: str,
    config: tuple[str, ...],
    agent: str | None,
    agent_runner_config: tuple[str, ...],
    url: str | None,
    config_json: str,
    agent_config_json: str,
    qualification_reference: str | None,
    qualify: bool,
) -> None:
    """Create a run through the API. Explicit --db selects legacy offline creation."""
    if _online(ctx, url):
        fields = {"acceptance_command_timeout_seconds": "number"}
        if config:
            detail = _run_api(url, f"/api/routines/{quote(routine_id, safe='')}")
            fields.update({p["name"]: p["type"] for p in detail["inputs"] if "type" in p})
        body = {
            "routine_id": routine_id,
            "repo_name": repo,
            "branch": branch,
            "agent_runner_type": agent,
            "config": _options(config_json, config, fields),
            "agent_runner_config": _options(agent_config_json, agent_runner_config, {}),
            "reliable_plan_qualification_reference": qualification_reference,
        }
        if qualify:
            if qualification_reference:
                raise click.UsageError("Choose --qualify or --qualification-reference.")
            body.pop("reliable_plan_qualification_reference")
            grant = _run_api(
                url,
                "/api/runs/reliable-plan-qualification",
                {"interaction_contract": "coding-v1", "launch": body},
            )
            body["reliable_plan_qualification_reference"] = grant["reference"]
        result = _run_api(url, "/api/runs", body)
        click.echo(
            json.dumps(result, indent=2) if ctx.obj["json"] else f"Created run {result['id']}"
        )
        return
    if config_json != "{}" or agent_config_json != "{}" or qualification_reference or qualify:
        raise click.UsageError("Use the online API for typed configuration and qualification.")

    async def _create() -> None:
        db_path = ctx.obj["db"]
        as_json = ctx.obj["json"]

        # Parse config
        cfg: dict[str, str] = {}
        for kv in config:
            if "=" not in kv:
                click.echo(f"Error: Invalid config format '{kv}'. Expected key=value", err=True)
                sys.exit(1)
            key, value = kv.split("=", 1)
            cfg[key] = value

        # Parse agent runner config
        agent_cfg: dict[str, str] = {}
        for kv in agent_runner_config:
            if "=" not in kv:
                click.echo(
                    f"Error: Invalid agent runner config format '{kv}'. Expected key=value",
                    err=True,
                )
                sys.exit(1)
            key, value = kv.split("=", 1)
            agent_cfg[key] = value

        async with _open_session(db_path) as session:
            # Discover routines
            routine_dirs = [
                (Path("routines"), RoutineSource.LOCAL),
            ]
            discovered = discover_routines(routine_dirs)

            # Find the routine
            routine_config = None
            matched_routine = None
            for routine in discovered:
                if routine.config.id == routine_id:
                    routine_config = routine.config
                    matched_routine = routine
                    break

            if routine_config is None or matched_routine is None:
                click.echo(f"Error: Routine '{routine_id}' not found", err=True)
                sys.exit(1)
            if routine_config.graph:
                raise click.UsageError("Graph programs require online launch.")

            # Create run
            run = create_run_from_routine(
                routine=routine_config,
                repo_name=repo,
                source_branch=branch,
                config=cfg,
                routine_source=matched_routine.source,
                routine_path=str(matched_routine.path) if matched_routine.commit else None,
                routine_commit=matched_routine.commit,
            )
            run.routine_embedded = routine_config.model_dump(mode="json", by_alias=True)
            if isinstance(matched_routine.path, Path):
                run.routine_source_dir = str(matched_routine.path.parent)

            try:
                validate_graph_routine(routine_config)
            except ValueError as exc:
                click.echo(f"Error: {exc}", err=True)
                sys.exit(1)

            # Set agent if provided
            if agent:
                try:
                    selected_runner = AgentRunnerType(agent)
                except ValueError:
                    click.echo(f"Error: Invalid agent runner type '{agent}'", err=True)
                    sys.exit(1)
                if not is_selectable_agent_runner_type(selected_runner):
                    click.echo(f"Error: Invalid agent runner type '{agent}'", err=True)
                    sys.exit(1)
                run.agent_runner_type = selected_runner
                if agent_cfg:
                    run.agent_runner_config = agent_cfg

            service = WorkflowService(session)
            run = await service.create_run(run)

        if as_json:
            result = {
                "id": run.id,
                "routine_id": run.routine_id,
                "repo_name": run.repo_name,
                "status": run.status.value,
                "agent_runner_type": run.agent_runner_type.value if run.agent_runner_type else None,
            }
            click.echo(json.dumps(result, indent=2))
        else:
            agent_str = (
                f" with agent {run.agent_runner_type.value}" if run.agent_runner_type else ""
            )
            click.echo(f"Created run {run.id}{agent_str}")

    asyncio.run(_create())


@runs.command("start")
@click.argument("run_id")
@click.option("--url", envvar="ORCHESTRATOR_URL", help="API base URL")
@click.pass_context
def start_run(ctx: click.Context, run_id: str, url: str | None) -> None:
    """Start a run (DRAFT -> ACTIVE)."""

    if _online(ctx, url):
        result = _run_api(url, f"/api/runs/{quote(run_id, safe='')}/start", {})
        click.echo(
            json.dumps(result, indent=2)
            if ctx.obj["json"]
            else f"Start requested for run {result['id']}"
        )
        return

    async def _start() -> None:
        db_path = ctx.obj["db"]
        as_json = ctx.obj["json"]

        async with _open_session(db_path) as session:
            try:
                run = await GraphRunLifecycleService(session).start_run(run_id)
                await session.commit()
                status_value = (await read_graph_lifecycle_view(session, run_id)).status

            except Exception as e:
                click.echo(f"Error: {e}", err=True)
                sys.exit(1)

        if as_json:
            result = {
                "id": run.id,
                "status": status_value,
                "agent_runner_type": run.agent_runner_type.value if run.agent_runner_type else None,
            }
            click.echo(json.dumps(result, indent=2))
        else:
            agent_str = (
                f" with agent {run.agent_runner_type.value}" if run.agent_runner_type else ""
            )
            click.echo(f"Start requested for run {run.id}{agent_str}")

    asyncio.run(_start())


@runs.command("watch")
@click.argument("run_id")
@click.option("--url", default="http://localhost:8000", help="API server URL")
@click.pass_context
def watch_run(ctx: click.Context, run_id: str, url: str) -> None:
    """Watch a run in real-time."""

    async def _watch() -> None:
        # Convert http:// to ws://
        ws_url = url.replace("http://", "ws://").replace("https://", "wss://")
        ws_url = f"{ws_url.rstrip('/')}/ws/runs/{run_id}"

        shutdown = False

        def signal_handler(sig: int, frame: object) -> None:
            nonlocal shutdown
            shutdown = True

        # Register Ctrl+C handler
        signal.signal(signal.SIGINT, signal_handler)

        click.echo(f"Watching run {run_id}... (Press Ctrl+C to stop)")

        try:
            async with websockets.connect(ws_url) as websocket:  # type: ignore[attr-defined]
                while not shutdown:
                    try:
                        # Set a short timeout so we can check shutdown flag
                        message = await asyncio.wait_for(websocket.recv(), timeout=0.5)
                        if ctx.obj["json"]:
                            # Output raw JSON
                            click.echo(message)
                        else:
                            # Parse and format
                            try:
                                event = json.loads(message)
                                event_type = event.get("event_type", "unknown")
                                timestamp = event.get("timestamp", "")
                                click.echo(f"[{timestamp}] {event_type}")
                                # Show key fields based on event type
                                if "task_id" in event:
                                    click.echo(f"  Task: {event.get('task_id')}")
                                if "status" in event:
                                    click.echo(f"  Status: {event.get('status')}")
                                if "message" in event:
                                    click.echo(f"  Message: {event.get('message')}")
                            except json.JSONDecodeError:
                                click.echo(message)
                    except asyncio.TimeoutError:
                        continue  # Check shutdown flag and loop

        except websockets.exceptions.WebSocketException as e:  # type: ignore[attr-defined]
            click.echo(f"WebSocket error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            if not shutdown:
                click.echo(f"Error: {e}", err=True)
                sys.exit(1)

        click.echo("\nStopped watching.")

    asyncio.run(_watch())


@runs.command("pause")
@click.argument("run_id")
@click.option("--url", default="http://localhost:8000", help="API server URL")
@click.pass_context
def pause_run(ctx: click.Context, run_id: str, url: str) -> None:
    """Pause a run (ACTIVE -> PAUSED)."""

    async def _pause() -> None:
        as_json = ctx.obj["json"]
        api_url = f"{url.rstrip('/')}/api/runs/{run_id}/pause"

        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(api_url)
                response.raise_for_status()
                result = response.json()

        except httpx.HTTPStatusError as e:
            if as_json:
                click.echo(json.dumps({"error": str(e), "status": e.response.status_code}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            if as_json:
                click.echo(json.dumps({"error": str(e)}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)

        if as_json:
            click.echo(json.dumps(result, indent=2))
        else:
            click.echo(f"Paused run {run_id}")
            click.echo(f"Status: {result.get('status')}")

    asyncio.run(_pause())


@runs.command("resume")
@click.argument("run_id")
@click.option("--url", default="http://localhost:8000", help="API server URL")
@click.option(
    "--agent-runner",
    "--agent",
    "-a",
    "agent",
    help="Agent runner type to switch to (openhands_local, cli_subprocess, codex_server, etc.)",
)
@click.option(
    "--agent-runner-config",
    "--agent-config",
    "-ac",
    multiple=True,
    help="Agent runner config key=value pairs",
)
@click.option(
    "--resume-strategy",
    type=click.Choice(["continue"]),
    help="Continue using the current checkout",
)
@click.pass_context
def resume_run(
    ctx: click.Context,
    run_id: str,
    url: str,
    agent: str | None,
    agent_runner_config: tuple[str, ...],
    resume_strategy: str | None,
) -> None:
    """Resume a run (PAUSED -> ACTIVE), optionally changing the agent runner."""

    async def _resume() -> None:
        as_json = ctx.obj["json"]
        api_url = f"{url.rstrip('/')}/api/runs/{run_id}/resume"

        # Build request body
        request_body: dict[str, Any] = {}

        if agent:
            # Validate agent runner type
            try:
                selected_runner = AgentRunnerType(agent)
                if not is_selectable_agent_runner_type(selected_runner):
                    raise ValueError(agent)
                request_body["agent_runner_type"] = agent
            except ValueError:
                click.echo(f"Error: Invalid agent runner type '{agent}'", err=True)
                sys.exit(1)

        # Parse agent runner config if provided
        if agent_runner_config:
            agent_cfg: dict[str, str] = {}
            for kv in agent_runner_config:
                if "=" not in kv:
                    click.echo(
                        f"Error: Invalid agent runner config format '{kv}'. Expected key=value",
                        err=True,
                    )
                    sys.exit(1)
                key, value = kv.split("=", 1)
                agent_cfg[key] = value
            request_body["agent_runner_config"] = agent_cfg
        if resume_strategy is not None:
            request_body["resume_strategy"] = resume_strategy

        try:
            async with httpx.AsyncClient() as client:
                # Send request body only if we have agent settings to change
                if request_body:
                    response = await client.post(api_url, json=request_body)
                else:
                    response = await client.post(api_url)
                response.raise_for_status()
                result = response.json()

        except httpx.HTTPStatusError as e:
            if as_json:
                click.echo(json.dumps({"error": str(e), "status": e.response.status_code}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            if as_json:
                click.echo(json.dumps({"error": str(e)}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)

        if as_json:
            click.echo(json.dumps(result, indent=2))
        else:
            agent_str = f" with agent {result.get('agent_runner_type')}" if agent else ""
            click.echo(f"Resumed run {run_id}{agent_str}")
            click.echo(f"Status: {result.get('status')}")

    asyncio.run(_resume())


@runs.command("resolve-unit")
@click.argument("run_id")
@click.argument("unit_id")
@click.argument("action", type=click.Choice(["extend", "accept"]))
@click.option(
    "--expected-revision",
    type=click.IntRange(min=1),
    help="Revision from pending-actions. Required after an operator extension.",
)
@click.option("--by", "budget_extension", type=click.IntRange(1, 10), help="Extra revisions")
@click.option("--guidance", help="Guidance for the worker's next revisions")
@click.option("--reason", help="Why the current candidate is accepted")
@click.option("--url", default="http://localhost:8000", help="API server URL")
@click.pass_context
def resolve_unit(
    ctx: click.Context,
    run_id: str,
    unit_id: str,
    action: str,
    expected_revision: int | None,
    budget_extension: int | None,
    guidance: str | None,
    reason: str | None,
    url: str,
) -> None:
    """Resolve a task unit that spent its revisions.

    EXTEND grants --by more revisions with optional --guidance; ACCEPT takes the
    current candidate over its failing evaluations. To stop instead, cancel the
    run. A run paused for this unit resumes once no unit is waiting.
    """
    if action == "extend" and budget_extension is None:
        click.echo("Error: extend requires --by", err=True)
        sys.exit(1)
    if action == "accept" and budget_extension is not None:
        click.echo("Error: accept takes no --by", err=True)
        sys.exit(1)

    async def _resolve() -> None:
        as_json = ctx.obj["json"]
        api_url = f"{url.rstrip('/')}/api/runs/{run_id}/graph/units/{unit_id}/resolution"
        body: dict[str, Any] = {"action": action}
        if expected_revision is not None:
            body["expected_revision"] = expected_revision
        if budget_extension is not None:
            body["budget_extension"] = budget_extension
        if guidance:
            body["guidance"] = guidance
        if reason:
            body["reason"] = reason
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(api_url, json=body)
                response.raise_for_status()
                result = response.json()
        except httpx.HTTPStatusError as e:
            detail = e.response.json().get("detail") if e.response.content else str(e)
            if as_json:
                click.echo(json.dumps({"error": detail, "status": e.response.status_code}))
            else:
                click.echo(f"Error: {detail}", err=True)
            sys.exit(1)
        if as_json:
            click.echo(json.dumps(result))
            return
        resumed = " and resumed the run" if result.get("resumed") else ""
        click.echo(f"Resolved unit {unit_id} with {action}{resumed}.")

    asyncio.run(_resolve())


@runs.command("cancel")
@click.argument("run_id")
@click.option("--url", default="http://localhost:8000", help="API server URL")
@click.pass_context
def cancel_run(ctx: click.Context, run_id: str, url: str) -> None:
    """Cancel a run (ACTIVE/PAUSED -> FAILED)."""

    async def _cancel() -> None:
        as_json = ctx.obj["json"]
        api_url = f"{url.rstrip('/')}/api/runs/{run_id}/cancel"

        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(api_url)
                response.raise_for_status()
                result = response.json()

        except httpx.HTTPStatusError as e:
            if as_json:
                click.echo(json.dumps({"error": str(e), "status": e.response.status_code}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            if as_json:
                click.echo(json.dumps({"error": str(e)}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)

        if as_json:
            click.echo(json.dumps(result, indent=2))
        else:
            click.echo(f"Cancelled run {run_id}")
            click.echo(f"Status: {result.get('status')}")

    asyncio.run(_cancel())


def format_run_status(result: dict[str, Any]) -> str:
    """Render the API run readback for the human-readable status command."""
    lines = [f"Run: {result.get('id')}", f"Status: {result.get('status')}"]
    if result.get("pause_reason"):
        lines.append(f"Pause reason: {result['pause_reason']}")
    if result.get("last_error"):
        lines.append(f"Error detail: {result['last_error']}")
    lines.append(f"Repository: {result.get('repo_name')}")
    if result.get("routine_id"):
        lines.append(f"Routine: {result['routine_id']}")
    if result.get("agent_runner_type"):
        lines.append(f"Agent Runner: {result['agent_runner_type']}")

    steps = result.get("steps", [])
    current_step_idx = result.get("current_step_index", 0)
    lines.append(f"\nSteps ({current_step_idx + 1}/{len(steps)}):")
    for i, step in enumerate(steps):
        status_icon = "✓" if step.get("completed") else "○"
        current_marker = "→" if i == current_step_idx else " "
        lines.append(f"  {current_marker} {status_icon} {step.get('title', 'Untitled')}")
        for task in step.get("tasks", []):
            lines.append(f"       - {task.get('title', 'Untitled')}: {task.get('status')}")

    lines.append(f"\nCreated: {result.get('created_at')}")
    if result.get("started_at"):
        lines.append(f"Started: {result['started_at']}")
    if result.get("completed_at"):
        lines.append(f"Completed: {result['completed_at']}")

    total_tokens = (
        result.get("total_tokens_read", 0)
        + result.get("total_tokens_write", 0)
        + result.get("total_tokens_cache", 0)
    )
    if total_tokens > 0:
        lines.append(f"\nTokens used: {total_tokens:,}")
        total_actions = result.get("total_num_actions", 0)
        if total_actions > 0:
            lines.append(f"Tool calls: {total_actions:,}")
        total_duration = result.get("total_duration_ms", 0)
        if total_duration > 0:
            lines.append(f"Duration: {total_duration / 1000:.0f}s")
        if result.get("estimated_cost_usd"):
            lines.append(f"Estimated cost: ${result['estimated_cost_usd']:.4f}")
    return "\n".join(lines)


@runs.command("status")
@click.argument("run_id")
@click.option("--url", default="http://localhost:8000", help="API server URL")
@click.pass_context
def status_run(ctx: click.Context, run_id: str, url: str) -> None:
    """Show run status and details."""

    async def _status() -> None:
        as_json = ctx.obj["json"]
        api_url = f"{url.rstrip('/')}/api/runs/{run_id}"

        try:
            async with httpx.AsyncClient(transport=ctx.obj.get("status_transport")) as client:
                response = await client.get(api_url)
                response.raise_for_status()
                result = response.json()

        except httpx.HTTPStatusError as e:
            if as_json:
                click.echo(json.dumps({"error": str(e), "status": e.response.status_code}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            if as_json:
                click.echo(json.dumps({"error": str(e)}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)

        if as_json:
            click.echo(json.dumps(result, indent=2))
        else:
            click.echo(format_run_status(result))

    asyncio.run(_status())


@runs.command("branch-status")
@click.argument("run_id")
@click.option("--url", default="http://localhost:8000", help="API server URL")
@click.pass_context
def branch_status(ctx: click.Context, run_id: str, url: str) -> None:
    """Show branch status for a run (behind/ahead, merge-ability)."""

    async def _branch_status() -> None:
        as_json = ctx.obj["json"]
        api_url = f"{url.rstrip('/')}/api/runs/{run_id}/branch-status"

        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(api_url)
                response.raise_for_status()
                result = response.json()

        except httpx.HTTPStatusError as e:
            if as_json:
                click.echo(json.dumps({"error": str(e), "status": e.response.status_code}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            if as_json:
                click.echo(json.dumps({"error": str(e)}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)

        if as_json:
            click.echo(json.dumps(result, indent=2))
        else:
            click.echo(f"Branch: {result.get('run_branch')}")
            click.echo(f"Source: {result.get('source_branch')}")
            click.echo(f"Behind: {result.get('behind_count')} commits")
            click.echo(f"Ahead:  {result.get('ahead_count')} commits")
            if result.get("has_conflicts"):
                click.echo("Merge:  CONFLICTS detected")
            elif result.get("can_merge_cleanly"):
                click.echo("Merge:  Clean merge possible")

    asyncio.run(_branch_status())


@runs.command("back-merge")
@click.argument("run_id")
@click.option("--url", default="http://localhost:8000", help="API server URL")
@click.pass_context
def back_merge_cmd(ctx: click.Context, run_id: str, url: str) -> None:
    """Pull source branch updates into run branch."""

    async def _back_merge() -> None:
        as_json = ctx.obj["json"]
        api_url = f"{url.rstrip('/')}/api/runs/{run_id}/back-merge"

        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(api_url)
                response.raise_for_status()
                result = response.json()

        except httpx.HTTPStatusError as e:
            if as_json:
                click.echo(json.dumps({"error": str(e), "status": e.response.status_code}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            if as_json:
                click.echo(json.dumps({"error": str(e)}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)

        if as_json:
            click.echo(json.dumps(result, indent=2))
        else:
            click.echo(f"Back-merge complete: {result.get('message')}")
            click.echo(f"Commit: {result.get('merge_commit')}")

    asyncio.run(_back_merge())


def _refusal_reason(error: httpx.HTTPStatusError) -> str:
    """Return the server's own explanation, or the HTTP error if it gave none."""
    try:
        body: Any = error.response.json()
    except ValueError:
        return str(error)
    for key in ("detail", "message"):
        if isinstance(body, dict):
            body = cast(dict[str, Any], body).get(key, body)
    return body if isinstance(body, str) else str(error)


@runs.command("merge-back")
@click.argument("run_id")
@click.option(
    "--strategy", type=click.Choice(["squash", "merge"]), default=None, help="Merge strategy"
)
@click.option("--url", default="http://localhost:8000", help="API server URL")
@click.pass_context
def merge_back_cmd(ctx: click.Context, run_id: str, strategy: str | None, url: str) -> None:
    """Merge run branch back into source branch."""

    async def _merge_back() -> None:
        as_json = ctx.obj["json"]
        api_url = f"{url.rstrip('/')}/api/runs/{run_id}/merge-back"

        request_body: dict[str, Any] = {}
        if strategy:
            request_body["strategy"] = strategy

        try:
            async with httpx.AsyncClient() as client:
                if request_body:
                    response = await client.post(api_url, json=request_body)
                else:
                    response = await client.post(api_url)
                response.raise_for_status()
                result = response.json()

        except httpx.HTTPStatusError as e:
            reason = _refusal_reason(e)
            if as_json:
                click.echo(json.dumps({"error": reason, "status": e.response.status_code}))
            else:
                click.echo(f"Error: {reason}", err=True)
            sys.exit(1)
        except Exception as e:
            if as_json:
                click.echo(json.dumps({"error": str(e)}))
            else:
                click.echo(f"Error: {e}", err=True)
            sys.exit(1)

        if as_json:
            click.echo(json.dumps(result, indent=2))
        else:
            click.echo(f"Merge-back complete: {result.get('message')}")
            click.echo(f"Strategy: {result.get('strategy')}")
            click.echo(f"Commit: {result.get('merge_commit')}")

    asyncio.run(_merge_back())
