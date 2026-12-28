"""CLI commands that talk to a server: what they send, print and exit with."""

import json
import signal
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result
from websockets.sync.server import ServerConnection, serve

from orchestrator.api import CreateRunRequest
from orchestrator.cli import cli
from tests.loopback_server import LoopbackServer


@pytest.fixture
def server() -> Iterator[LoopbackServer]:
    loopback = LoopbackServer()
    yield loopback
    loopback.close()


def run_cli(*arguments: str, json_output: bool = False, **environment: str) -> Result:
    prefix = ["--json"] if json_output else []
    return CliRunner().invoke(cli, [*prefix, *arguments], env=environment)


RUN_COMMANDS = [
    pytest.param(
        ["pause", "run-1"],
        ("POST", "/api/runs/run-1/pause", None),
        {"status": "paused"},
        ["Paused run run-1", "Status: paused"],
        id="pause",
    ),
    pytest.param(
        ["cancel", "run-1"],
        ("POST", "/api/runs/run-1/cancel", None),
        {"status": "cancelled"},
        ["Cancelled run run-1", "Status: cancelled"],
        id="cancel",
    ),
    pytest.param(
        ["resume", "run-1"],
        ("POST", "/api/runs/run-1/resume", None),
        {"status": "active"},
        ["Resumed run run-1", "Status: active"],
        id="resume",
    ),
    pytest.param(
        ["resume", "run-1", "--agent", "codex_server", "-ac", "model=a=b"]
        + ["--resume-strategy", "continue"],
        (
            "POST",
            "/api/runs/run-1/resume",
            {
                "agent_runner_type": "codex_server",
                "agent_runner_config": {"model": "a=b"},
                "resume_strategy": "continue",
            },
        ),
        {"status": "active", "agent_runner_type": "codex_server"},
        ["Resumed run run-1 with agent codex_server"],
        id="resume-with-another-runner",
    ),
    pytest.param(
        ["resolve-unit", "run-1", "unit-1", "extend", "--by", "2", "--guidance", "Smaller steps"],
        (
            "POST",
            "/api/runs/run-1/graph/units/unit-1/resolution",
            {"action": "extend", "budget_extension": 2, "guidance": "Smaller steps"},
        ),
        {"resumed": True},
        ["Resolved unit unit-1 with extend and resumed the run."],
        id="extend-unit",
    ),
    pytest.param(
        ["resolve-unit", "run-1", "unit-1", "accept", "--reason", "Good enough"],
        (
            "POST",
            "/api/runs/run-1/graph/units/unit-1/resolution",
            {"action": "accept", "reason": "Good enough"},
        ),
        {"resumed": False},
        ["Resolved unit unit-1 with accept."],
        id="accept-unit",
    ),
    pytest.param(
        ["branch-status", "run-1"],
        ("GET", "/api/runs/run-1/branch-status", None),
        {
            "run_branch": "orchestrator/run-1",
            "source_branch": "main",
            "behind_count": 2,
            "ahead_count": 3,
            "can_merge_cleanly": True,
        },
        [
            "Branch: orchestrator/run-1",
            "Source: main",
            "Behind: 2 commits",
            "Ahead:  3 commits",
            "Merge:  Clean merge possible",
        ],
        id="branch-status-clean",
    ),
    pytest.param(
        ["branch-status", "run-1"],
        ("GET", "/api/runs/run-1/branch-status", None),
        {"has_conflicts": True, "can_merge_cleanly": False},
        ["Merge:  CONFLICTS detected"],
        id="branch-status-conflicts",
    ),
    pytest.param(
        ["back-merge", "run-1"],
        ("POST", "/api/runs/run-1/back-merge", None),
        {"message": "merged main", "merge_commit": "abc123"},
        ["Back-merge complete: merged main", "Commit: abc123"],
        id="back-merge",
    ),
    pytest.param(
        ["merge-back", "run-1"],
        ("POST", "/api/runs/run-1/merge-back", None),
        {"message": "merged", "strategy": "merge", "merge_commit": "def456"},
        ["Merge-back complete: merged", "Strategy: merge", "Commit: def456"],
        id="merge-back",
    ),
    pytest.param(
        ["merge-back", "run-1", "--strategy", "squash"],
        ("POST", "/api/runs/run-1/merge-back", {"strategy": "squash"}),
        {"message": "merged", "strategy": "squash", "merge_commit": "def456"},
        ["Strategy: squash"],
        id="merge-back-squash",
    ),
]


@pytest.mark.parametrize(("arguments", "request_sent", "reply", "lines"), RUN_COMMANDS)
def test_run_command_sends_its_request_and_reports_the_answer(
    server: LoopbackServer,
    arguments: list[str],
    request_sent: tuple[str, str, Any],
    reply: dict[str, Any],
    lines: list[str],
) -> None:
    method, path, _body = request_sent
    server.reply(method, path, reply)

    text = run_cli("runs", *arguments, "--url", server.url)
    as_json = run_cli("runs", *arguments, "--url", server.url + "/", json_output=True)

    assert text.exit_code == 0, text.output
    assert [line for line in lines if line not in text.output.splitlines()] == []
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.output) == reply
    assert [tuple(request[:3]) for request in server.requests] == [request_sent] * 2


@pytest.mark.parametrize(
    "arguments",
    [
        ["pause", "gone"],
        ["cancel", "gone"],
        ["resume", "gone"],
        ["resolve-unit", "gone", "unit-1", "accept"],
        ["status", "gone"],
        ["branch-status", "gone"],
        ["back-merge", "gone"],
        ["merge-back", "gone"],
    ],
    ids=lambda arguments: arguments[0],
)
def test_run_command_fails_when_the_server_refuses(
    server: LoopbackServer, arguments: list[str]
) -> None:
    text = run_cli("runs", *arguments, "--url", server.url)
    as_json = run_cli("runs", *arguments, "--url", server.url, json_output=True)

    assert (text.exit_code, as_json.exit_code) == (1, 1)
    assert "Error: " in text.output
    refusal = json.loads(as_json.output)
    assert refusal["status"] == 404
    assert refusal["error"]


@pytest.mark.parametrize(
    "body",
    [
        {"error": "secret_in_run_history", "message": "a commit holds .env"},
        {"detail": {"message": "a commit holds .env", "gates": []}},
        {"detail": "a commit holds .env"},
    ],
    ids=["message", "structured-detail", "detail"],
)
def test_merge_back_says_why_the_server_refused(
    server: LoopbackServer, body: dict[str, Any]
) -> None:
    server.reply("POST", "/api/runs/run-1/merge-back", body, status=409)

    text = run_cli("runs", "merge-back", "run-1", "--url", server.url)
    as_json = run_cli("runs", "merge-back", "run-1", "--url", server.url, json_output=True)

    assert (text.exit_code, as_json.exit_code) == (1, 1)
    assert "Error: a commit holds .env" in text.output
    assert json.loads(as_json.output) == {"error": "a commit holds .env", "status": 409}


@pytest.mark.parametrize(
    "command", ["pause", "cancel", "resume", "status", "branch-status", "back-merge", "merge-back"]
)
def test_run_command_fails_when_no_server_listens(command: str) -> None:
    unreachable = ("--url", "http://127.0.0.1:9")
    text = run_cli("runs", command, "run-1", *unreachable)
    as_json = run_cli("runs", command, "run-1", *unreachable, json_output=True)

    assert (text.exit_code, as_json.exit_code) == (1, 1)
    assert "Error: " in text.output
    assert json.loads(as_json.output)["error"]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--agent", "no_such_runner"], "Invalid agent runner type 'no_such_runner'"),
        (["-ac", "model"], "Invalid agent runner config format 'model'. Expected key=value"),
    ],
)
def test_resume_rejects_bad_runner_options_without_a_request(
    server: LoopbackServer, arguments: list[str], message: str
) -> None:
    result = run_cli("runs", "resume", "run-1", *arguments, "--url", server.url)

    assert result.exit_code == 1
    assert message in result.output
    assert server.requests == []


CREATE = ("runs", "create", "demo routine", "--repo", "app", "--branch", "main")


def test_create_converts_options_to_the_types_the_routine_declares(
    server: LoopbackServer,
) -> None:
    server.reply(
        "GET",
        "/api/routines/demo%20routine",
        {"inputs": [{"name": "count", "type": "integer"}, {"name": "title", "type": "string"}]},
    )
    server.reply("POST", "/api/runs", {"id": "run-9", "status": "draft"})

    result = run_cli(
        *CREATE,
        *("--config", "count=3", "--config", "title=3", "--config-json", '{"tags": ["a"]}'),
        *("--agent", "codex_server", "--agent-config-json", '{"model": "m"}'),
        ORCHESTRATOR_URL=server.url,
        ORCHESTRATOR_API_TOKEN="test-token",
    )

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "Created run run-9"
    created = server.requests[-1]
    assert (created.method, created.path) == ("POST", "/api/runs")
    assert {request.authorization for request in server.requests} == {"Bearer test-token"}
    accepted = CreateRunRequest.model_validate(created.body)
    assert accepted.routine_id == "demo routine"
    assert (accepted.repo_name, accepted.branch) == ("app", "main")
    assert accepted.config == {"count": 3, "title": "3", "tags": ["a"]}
    assert accepted.agent_runner_config == {"model": "m"}


def test_create_with_qualify_launches_under_the_granted_reference(server: LoopbackServer) -> None:
    grant_path = "/api/runs/reliable-plan-qualification"
    server.reply("POST", grant_path, {"reference": "grant-1"})
    server.reply("POST", "/api/runs", {"id": "run-9"})

    result = run_cli(*CREATE, "--qualify", "--url", server.url, json_output=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"id": "run-9"}
    grant, launch = server.requests
    assert grant.path == grant_path
    assert "reliable_plan_qualification_reference" not in grant.body["launch"]
    assert launch.body == {
        **grant.body["launch"],
        "reliable_plan_qualification_reference": "grant-1",
    }


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--config-json", "[]"], "expected a JSON object"),
        (["--config-json", "{"], ""),
        (["--agent-runner-config", "model"], "expected one key=value per field"),
        (
            ["--agent-config-json", '{"model": "a"}', "--agent-runner-config", "model=b"],
            "expected one key=value per field (model)",
        ),
        (
            ["--qualify", "--qualification-reference", "grant-1"],
            "Choose --qualify or --qualification-reference.",
        ),
    ],
)
def test_create_rejects_unusable_options_without_creating_a_run(
    server: LoopbackServer, options: list[str], message: str
) -> None:
    result = run_cli(*CREATE, *options, "--url", server.url)

    assert result.exit_code != 0
    assert "Error" in result.output
    assert message in result.output
    assert server.requests == []


def test_explicit_database_and_server_are_mutually_exclusive(
    server: LoopbackServer, tmp_path: Path
) -> None:
    result = CliRunner().invoke(
        cli, ["--db", str(tmp_path / "local.db"), *CREATE, "--url", server.url]
    )

    assert result.exit_code != 0
    assert "Choose --db for offline runs or --url for the server." in result.output
    assert server.requests == []


def test_start_requests_the_run_and_reports_a_refusal(server: LoopbackServer) -> None:
    server.reply("POST", "/api/runs/run-1/start", {"id": "run-1", "status": "active"})
    server.reply("POST", "/api/runs/run-2/start", {"detail": "already active"}, status=409)

    started = run_cli("runs", "start", "run-1", "--url", server.url)
    refused = run_cli("runs", "start", "run-2", "--url", server.url)
    unreachable = run_cli("runs", "start", "run-1", "--url", "http://127.0.0.1:9")

    assert (started.exit_code, started.output.strip()) == (0, "Start requested for run run-1")
    assert refused.exit_code == 1
    assert "HTTP 409" in refused.output and "already active" in refused.output
    assert unreachable.exit_code == 1
    assert "Run API unavailable at http://127.0.0.1:9" in unreachable.output


def test_status_shows_progress_failure_and_usage(server: LoopbackServer) -> None:
    server.reply(
        "GET",
        "/api/runs/run-1",
        {
            "id": "run-1",
            "status": "paused",
            "pause_reason": "budget",
            "last_error": "spent",
            "repo_name": "app",
            "routine_id": "demo",
            "agent_runner_type": "codex_server",
            "current_step_index": 1,
            "steps": [
                {"title": "Plan", "completed": True, "tasks": []},
                {"title": "Build", "tasks": [{"title": "Code", "status": "building"}]},
            ],
            "created_at": "2026-01-01",
            "started_at": "2026-01-02",
            "total_tokens_read": 1000,
            "total_tokens_write": 200,
            "total_tokens_cache": 34,
            "total_num_actions": 7,
            "total_duration_ms": 61000,
            "estimated_cost_usd": 0.5,
        },
    )

    result = run_cli("runs", "status", "run-1", "--url", server.url)

    assert result.exit_code == 0, result.output
    for fact in (
        *("Status: paused", "Pause reason: budget", "Error detail: spent", "Repository: app"),
        *("Routine: demo", "Agent Runner: codex_server", "Steps (2/2):", "✓ Plan", "→ ○ Build"),
        *("- Code: building", "Started: 2026-01-02", "Tokens used: 1,234", "Tool calls: 7"),
        *("Duration: 61s", "Estimated cost: $0.5000"),
    ):
        assert fact in result.output
    assert "Completed:" not in result.output


@pytest.fixture
def interrupt_handler() -> Iterator[None]:
    """`runs watch` installs its own Ctrl+C handler; give the previous one back."""
    previous = signal.getsignal(signal.SIGINT)
    yield
    signal.signal(signal.SIGINT, previous)


@pytest.mark.parametrize("json_output", [False, True])
def test_watch_prints_each_event_of_the_run(interrupt_handler: None, json_output: bool) -> None:
    paths: list[str] = []
    event = {
        "event_type": "task_status_changed",
        "timestamp": "12:00",
        "task_id": "task-1",
        "status": "done",
        "message": "finished",
    }

    def stream(connection: ServerConnection) -> None:
        assert connection.request is not None
        paths.append(connection.request.path)
        connection.send(json.dumps(event))
        connection.send("not json")

    with serve(stream, "127.0.0.1", 0) as websocket_server:
        thread = threading.Thread(target=websocket_server.serve_forever)
        thread.start()
        port = websocket_server.socket.getsockname()[1]
        result = run_cli(
            *("runs", "watch", "run-1", "--url", f"http://127.0.0.1:{port}/"),
            json_output=json_output,
        )
        websocket_server.shutdown()
        thread.join()

    assert paths == ["/ws/runs/run-1"]
    lines = result.output.splitlines()
    shown = (
        [json.dumps(event)]
        if json_output
        else [
            "[12:00] task_status_changed",
            "  Task: task-1",
            "  Status: done",
            "  Message: finished",
        ]
    )
    assert [line for line in (*shown, "not json") if line not in lines] == []


def test_watch_fails_when_no_server_listens(interrupt_handler: None) -> None:
    result = run_cli("runs", "watch", "run-1", "--url", "http://127.0.0.1:9")

    assert result.exit_code == 1
    assert "Error: " in result.output


def test_routine_shown_from_the_server(server: LoopbackServer) -> None:
    routine = {
        "id": "demo",
        "name": "Demo",
        "description": "Shows things",
        "source": "local",
        "inputs": [{"name": "goal", "description": "What to do", "required": True}],
        "steps": [{"title": "Build", "task_count": 2}],
    }
    server.reply("GET", "/api/routines/demo", routine)

    text = run_cli("routines", "show", "demo", "--url", server.url)
    as_json = run_cli("routines", "show", "demo", "--url", server.url, json_output=True)
    missing = run_cli("routines", "show", "other", "--url", server.url, json_output=True)

    assert text.exit_code == 0, text.output
    for fact in ("Routine: Demo", "- goal: What to do [required]", "1. Build (2 tasks)"):
        assert fact in text.output
    assert json.loads(as_json.output) == routine
    assert (missing.exit_code, json.loads(missing.output)["status"]) == (1, 404)
