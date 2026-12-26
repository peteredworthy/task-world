"""Every request the CLI sends exists in the real API."""

from pathlib import Path

from click.testing import CliRunner
from starlette.routing import Match, Route

from orchestrator.api import create_app
from orchestrator.cli import cli
from tests.loopback_server import LoopbackServer


def test_cli_commands_only_use_paths_and_methods_of_the_api(tmp_path: Path) -> None:
    app = create_app(db_path=str(tmp_path / "unused.db"))
    server = LoopbackServer()
    create = ("runs", "create", "demo", "--repo", "app", "--branch", "main")
    try:
        server.reply("GET", "/api/routines/demo", {"inputs": []})
        server.reply("POST", "/api/runs/reliable-plan-qualification", {"reference": "grant"})
        for arguments in (
            (*create, "--config", "a=b", "--qualify"),
            ("runs", "start", "run-1"),
            ("runs", "pause", "run-1"),
            ("runs", "resume", "run-1"),
            ("runs", "cancel", "run-1"),
            ("runs", "status", "run-1"),
            ("runs", "resolve-unit", "run-1", "unit-1", "accept"),
            ("runs", "branch-status", "run-1"),
            ("runs", "back-merge", "run-1"),
            ("runs", "merge-back", "run-1"),
            ("routines", "show", "demo"),
        ):
            CliRunner().invoke(cli, [*arguments, "--url", server.url])
    finally:
        server.close()

    assert len(server.requests) == 13
    unknown = [
        (request.method, request.path)
        for request in server.requests
        if not any(
            route.matches(
                {"type": "http", "method": request.method, "path": request.path, "headers": []}
            )[0]
            is Match.FULL
            for route in app.routes
            if isinstance(route, Route)
        )
    ]
    assert unknown == []
    # `runs watch` follows this socket.
    watched = {"type": "websocket", "path": "/ws/runs/run-1", "headers": []}
    assert any(route.matches(watched)[0] is Match.FULL for route in app.routes)
