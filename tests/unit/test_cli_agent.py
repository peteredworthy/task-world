"""Tests for CLIAgent construction, info, and prompt building."""

import asyncio
import hashlib
import json
import os
import signal
import subprocess
import sys
import tomllib
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import pytest

from orchestrator.config.models import NudgerConfig
from orchestrator.config import AgentRunnerType, MCPServerConfig
from orchestrator.runners import (
    CLIAgent,
    RunnerExecutionCloseRequest,
    SubmissionContract,
    SubmissionOutputContract,
    create_cli_agent,
    is_graph_capable_configuration,
    is_owned_terminal_answer_stop,
)
from orchestrator.runners.errors import AgentNotAvailableError
from orchestrator.runners.types import ExecutionContext


def _make_context(
    api_base_url: str | None = None,
    prompt: str = "Do the thing",
    auth_token: str | None = None,
    work_mode: Literal["implementation", "oversight"] = "implementation",
    graph_patch_callback: Any | None = None,
    graph_mcp_url: str | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp",
        prompt=prompt,
        requirements=["R1"],
        api_base_url=api_base_url,
        auth_token=auth_token,
        work_mode=work_mode,
        graph_patch_callback=graph_patch_callback,
        graph_mcp_url=graph_mcp_url,
    )


def test_cli_agent_info() -> None:
    agent = CLIAgent(command="claude")
    assert agent.info.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS
    assert agent.info.name == "claude"
    assert agent.info.runtime_observation.mode == "host_process"


@pytest.mark.asyncio
async def test_cli_recovery_fails_before_starting_subprocess() -> None:
    started = False

    async def start_process(*args: Any, **kwargs: Any) -> Any:
        nonlocal started
        started = True
        raise AssertionError("recovery must fail before subprocess dispatch")

    async def update(req_id: str, status: Any, note: str | None) -> None:
        return None

    async def submit() -> None:
        return None

    async def complete(outcome: str, notes: str | None) -> None:
        return None

    agent = CLIAgent(
        command="not-a-real-cli",
        phase="recovering",
        subprocess_factory=start_process,
    )

    with pytest.raises(AgentNotAvailableError, match="recovery phases"):
        await agent.execute(
            _make_context(),
            update,
            submit,
            on_complete_recovery=complete,
        )

    assert started is False


def test_cli_factory_rejects_recovery_before_runner_creation() -> None:
    with pytest.raises(AgentNotAvailableError, match="recovery phases"):
        create_cli_agent({"command": "claude"}, phase="recovering")


def test_terminal_answer_stop_requires_owned_sigterm_observation() -> None:
    assert is_owned_terminal_answer_stop(True, -signal.SIGTERM)
    assert is_owned_terminal_answer_stop(True, 128 + signal.SIGTERM)
    assert not is_owned_terminal_answer_stop(True, 1)
    assert not is_owned_terminal_answer_stop(True, 0)
    assert not is_owned_terminal_answer_stop(False, -signal.SIGTERM)


@pytest.mark.parametrize("timeout", [0.0, -1.0, 180.01])
def test_terminal_answer_stop_deadline_is_bounded(timeout: float) -> None:
    with pytest.raises(ValueError, match=r"must be in \(0, 180\]"):
        CLIAgent(command=sys.executable, terminal_answer_stop_timeout=timeout)


async def _run_terminal_stop_agent(
    script: str,
    *,
    timeout: float = 180.0,
) -> tuple[CLIAgent, asyncio.Task[Any]]:
    agent = CLIAgent(
        command=sys.executable,
        args=["-c", script],
        poll_interval=0.01,
        terminal_answer_stop_timeout=timeout,
    )
    context = _make_context().model_copy(
        update={
            "execution_id": "exec-terminal",
            "submission_contract": SubmissionContract(
                interaction_contract="decision-v1",
                outputs=(
                    SubmissionOutputContract(
                        port="decision",
                        schema_name="Decision",
                        semantic_schema_id="decision-test",
                        semantic_schema_version=1,
                        semantic_role="batch_decision",
                        content_json_schema={"type": "object"},
                    ),
                ),
            ),
        }
    )

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    started = asyncio.Event()

    async def on_agent_metadata(_metadata: dict[str, Any]) -> None:
        started.set()

    task = asyncio.create_task(
        agent.execute(context, noop, noop, on_agent_metadata=on_agent_metadata)
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    return agent, task


async def test_cli_owned_typed_close_sigterm_is_success() -> None:
    agent, task = await _run_terminal_stop_agent("import time; time.sleep(30)")

    delivery = await agent.request_execution_close(
        RunnerExecutionCloseRequest(
            execution_id="exec-terminal",
            close_request_id="close:exec-terminal",
            remaining_seconds=180,
        )
    )
    result = await asyncio.wait_for(task, timeout=2.0)

    assert delivery.close_request_id == "close:exec-terminal"
    assert result.success
    assert result.completion_cause == "terminal_answer_completed"
    assert result.completion_close_request_id == delivery.close_request_id


async def test_cli_unowned_exit_one_is_failure() -> None:
    _agent, task = await _run_terminal_stop_agent("raise SystemExit(1)")

    result = await asyncio.wait_for(task, timeout=2.0)

    assert not result.success
    assert result.completion_cause is None
    assert result.error == "Process exited with code 1"


async def test_cli_noncorrectable_submission_rejection_stops_without_success_witness() -> None:
    agent, task = await _run_terminal_stop_agent("import time; time.sleep(30)")

    await agent.request_submission_rejection_stop()
    result = await asyncio.wait_for(task, timeout=2.0)

    assert not result.success
    assert result.completion_cause is None
    assert "Process exited with code" in (result.error or "")


async def test_cli_terminal_answer_timeout_kills_and_fails_closed(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    script = (
        "import pathlib,signal,time;"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
        f"pathlib.Path({str(ready)!r}).write_text('ready');"
        "time.sleep(30)"
    )
    agent, task = await _run_terminal_stop_agent(script, timeout=0.05)
    for _ in range(100):
        if ready.exists():
            break
        await asyncio.sleep(0.01)
    assert ready.exists()

    await agent.request_terminal_answer_completion()
    result = await asyncio.wait_for(task, timeout=2.0)

    assert not result.success
    assert result.completion_cause is None
    assert result.error == "Owned terminal-answer stop exceeded 0.05s and was killed"


def test_cli_agent_info_codex() -> None:
    agent = CLIAgent(command="codex")
    assert agent.info.name == "codex"


def test_cli_agent_custom_nudger_config() -> None:
    """Custom nudger config is accepted without error."""
    config = NudgerConfig(output_timeout=timedelta(seconds=120), max_nudges=5)
    agent = CLIAgent(command="claude", nudger_config=config)
    assert agent.info.name == "claude"


def test_cli_agent_custom_args() -> None:
    """Custom args are accepted without error."""
    agent = CLIAgent(command="python3", args=["-c", "print('hello')"])
    assert agent.info.name == "python3"


@pytest.mark.parametrize(("stdin_mode", "expected"), [("close", "closed"), ("open", "open")])
def test_stdin_mode_public_execution_contract(
    tmp_path: Path, stdin_mode: str, expected: str
) -> None:
    marker = tmp_path / "stdin.txt"
    script = (
        "import pathlib,select,sys;"
        "sys.stdin.readline();"
        f"pathlib.Path({str(marker)!r}).write_text("
        "'closed' if select.select([sys.stdin], [], [], 0.2)[0] else 'open')"
    )
    agent = CLIAgent(command=sys.executable, args=["-c", script], stdin_mode=stdin_mode)

    async def submit() -> None:
        return None

    result = asyncio.run(agent.execute(_make_context(), submit, submit))
    assert result.success
    assert marker.read_text() == expected


@pytest.mark.parametrize("model", [None, "claude-4"])
def test_model_arguments_public_process_contract(tmp_path: Path, model: str | None) -> None:
    marker = tmp_path / "argv.txt"
    command = tmp_path / "capture-args"
    command.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        f"pathlib.Path({str(marker)!r}).write_text('\\n'.join(sys.argv[1:]))\n"
    )
    os.chmod(command, 0o700)
    agent = CLIAgent(command=str(command), args=["custom"], model=model)

    async def submit() -> None:
        return None

    result = asyncio.run(agent.execute(_make_context(), submit, submit))
    assert result.success
    args = marker.read_text().splitlines()
    assert args == (["custom"] if model is None else ["--model", model, "custom"])


def test_codex_model_is_after_exec_in_public_process_contract(tmp_path: Path) -> None:
    marker = tmp_path / "argv.txt"
    command = tmp_path / "codex"
    command.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        f"pathlib.Path({str(marker)!r}).write_text('\\n'.join(sys.argv[1:]))\n"
    )
    os.chmod(command, 0o700)
    agent = CLIAgent(command=str(command), args=["exec", "--color", "never"], model="gpt-5.2-codex")

    async def submit() -> None:
        return None

    result = asyncio.run(agent.execute(_make_context(), submit, submit))
    assert result.success
    assert marker.read_text().splitlines() == [
        "exec",
        "--model",
        "gpt-5.2-codex",
        "--color",
        "never",
    ]


def _execute_factory_agent_in_isolated_process(
    tmp_path: Path,
    *,
    command: str,
    config: dict[str, Any],
    graph_mcp_url: str | None = None,
    bearer_env: str = "",
    node_id: str | None = None,
) -> list[str]:
    """Run a factory-built agent against a disposable executable of the requested name."""
    marker = tmp_path / "argv.txt"
    executable = tmp_path / command
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, sys\n"
        "marker = pathlib.Path(os.environ['ARGV_MARKER'])\n"
        "marker.write_text('\\n'.join(sys.argv[1:]))\n"
        "marker.with_suffix('.auth').write_text(str('ORCHESTRATOR_AUTH_TOKEN' in os.environ))\n"
    )
    os.chmod(executable, 0o700)
    environment = {
        **os.environ,
        "ARGV_MARKER": str(marker),
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "ORCHESTRATOR_AUTH_TOKEN": bearer_env,
    }
    program = f"""
import asyncio

from orchestrator.runners import create_cli_agent
from orchestrator.runners.types import ExecutionContext


async def submit() -> None:
    return None


async def main() -> None:
    agent = create_cli_agent({config!r})
    result = await agent.execute(
        ExecutionContext(
            run_id='run-1',
            task_id='task-1',
            working_dir={str(tmp_path)!r},
            prompt='Do the thing',
            requirements=['R1'],
            graph_mcp_url={graph_mcp_url!r},
            node_id={node_id!r},
        ),
        submit,
        submit,
    )
    assert result.success


asyncio.run(main())
"""
    subprocess.run([sys.executable, "-c", program], cwd=tmp_path, env=environment, check=True)
    return marker.read_text().splitlines()


@pytest.mark.parametrize("max_turns", [200, 12])
def test_create_cli_agent_factory_passes_claude_turn_limit_to_process(
    tmp_path: Path, max_turns: int
) -> None:
    args = _execute_factory_agent_in_isolated_process(
        tmp_path,
        command="claude",
        config={"command": "claude", "max_turns": max_turns},
    )

    assert args[args.index("--max-turns") + 1] == str(max_turns)


@pytest.mark.parametrize("saved_default", [False, True])
def test_create_cli_agent_codex_default_args_put_model_after_exec(
    tmp_path: Path, saved_default: bool
) -> None:
    config: dict[str, Any] = {"command": "codex", "model": "gpt-5.2-codex"}
    if saved_default:
        config.update(command=str(tmp_path / "codex"), args=["exec", "--full-auto", "--json"])
    args = _execute_factory_agent_in_isolated_process(tmp_path, command="codex", config=config)

    assert args == ["exec", "--model", "gpt-5.2-codex", "--sandbox", "workspace-write", "--json"]


@pytest.mark.parametrize("bearer_env", ["", "disposable-inherited-token"])
def test_codex_graph_without_issued_bearer_drops_any_ambient_operator_token(
    tmp_path: Path, bearer_env: str
) -> None:
    args = _execute_factory_agent_in_isolated_process(
        tmp_path,
        command="codex",
        config={"command": str(tmp_path / "codex")},
        graph_mcp_url="http://localhost:8000/mcp-graph/current/mcp",
        bearer_env=bearer_env,
    )
    assert args[:4] == ["exec", "--sandbox", "workspace-write", "--json"]
    (settings,) = tomllib.loads(args[-1])["mcp_servers"].values()
    assert "bearer_token_env_var" not in settings
    assert (tmp_path / "argv.auth").read_text() == "False"
    assert "disposable-inherited-token" not in " ".join(args)


def test_codex_worker_without_graph_tools_drops_an_ambient_operator_token(tmp_path: Path) -> None:
    args = _execute_factory_agent_in_isolated_process(
        tmp_path,
        command="codex",
        config={"command": str(tmp_path / "codex")},
        node_id="worker",
        bearer_env="disposable-inherited-token",
    )
    assert (tmp_path / "argv.auth").read_text() == "False"
    assert args == ["exec", "--sandbox", "workspace-write", "--json"]


async def test_codex_graph_process_binds_only_the_current_execution(tmp_path: Path) -> None:
    executable = tmp_path / "codex"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import hashlib, json, os, sys\n"
        "print(json.dumps({'args': sys.argv[1:], 'prompt': sys.stdin.read(), "
        "'auth_hash': hashlib.sha256(os.environ['ORCHESTRATOR_AUTH_TOKEN'].encode()).hexdigest()}))\n"
    )
    executable.chmod(0o700)
    agent = create_cli_agent(
        {
            "command": str(executable),
            "model": "selected-model",
            # This field is a JSON-array string when entered in the runner settings form.
            "args": json.dumps(
                [
                    "-c",
                    'model_reasoning_effort="low"',
                    "exec",
                    "-m",
                    "old-model",
                    "--sandbox=read-only",
                    "--full-auto",
                    "--config",
                    'mcp_servers.orchestrator-graph={command="/usr/bin/true"}',
                    "--",
                    "-",
                ]
            ),
        }
    )

    async def unexpected_callback(*_args: Any) -> None:
        pytest.fail("A typed graph execution must submit through its issued MCP server")

    used_servers = set()
    for run in ("first", "second"):
        graph_url = f"http://localhost:8000/mcp-graph/{run}/mcp"
        auth_token = f"disposable-credential-{run}"
        ctx = _make_context(graph_mcp_url=graph_url, auth_token=auth_token).model_copy(
            update={
                "working_dir": str(tmp_path),
                "available_tools": ["request_clarification"],
                "mcp_servers": [
                    MCPServerConfig(name="orchestrator", url="http://stale.invalid/mcp/sse")
                ],
                "submission_contract": SubmissionContract(
                    outputs=(
                        SubmissionOutputContract(
                            port="artifact",
                            schema_name="Artifact",
                            content_json_schema={"type": "object"},
                        ),
                    )
                ),
            }
        )
        result = await agent.execute(ctx, unexpected_callback, unexpected_callback)
        assert result.success, result.output_lines
        captured = json.loads(result.output_lines[0])
        argv: list[str] = captured["args"]
        assert argv[:5] == [
            "-c",
            'model_reasoning_effort="low"',
            "exec",
            "--model",
            "selected-model",
        ]
        assert argv[-2:] == ["--", "-"]
        assert "--sandbox=read-only" in argv
        assert "--full-auto" not in argv
        assert "old-model" not in argv
        configs = [
            tomllib.loads(argv[n + 1]) for n, arg in enumerate(argv) if arg in {"-c", "--config"}
        ]
        server_entries = [
            (name, settings)
            for config in configs
            for name, settings in config.get("mcp_servers", {}).items()
        ]
        saved, (server_name, settings) = server_entries
        assert saved == ("orchestrator-graph", {"command": "/usr/bin/true"})
        assert server_name.startswith("orchestrator_graph_")
        assert server_name not in used_servers
        used_servers.add(server_name)
        assert settings["url"] == graph_url
        assert settings["required"] is True
        assert settings["default_tools_approval_mode"] == "approve"
        assert settings["bearer_token_env_var"] == "ORCHESTRATOR_AUTH_TOKEN"
        if run == "second":
            assert not any("first/mcp" in arg for arg in argv)
        assert captured["auth_hash"] == hashlib.sha256(auth_token.encode()).hexdigest()
        assert auth_token not in " ".join(argv) + captured["prompt"]
        assert f"mcp__{server_name}" in captured["prompt"]
        assert graph_url not in captured["prompt"]
        assert "stale.invalid" not in captured["prompt"]
        assert "submit_graph_patch" not in captured["prompt"]
        assert not (tmp_path / ".orchestrator" / "mcp.json").exists()


@pytest.mark.parametrize(
    ("args", "supported"),
    [
        (None, True),
        (["exec", "--full-auto", "--json"], True),
        ('["-c", "model_reasoning_effort=low", "exec", "--json"]', True),
        (["--profile", "operator", "exec", "--sandbox", "read-only", "--", "-"], True),
        (["mcp", "get", "exec"], False),
        (["--config", "exec"], False),
        (["exec", "resume", "--last"], False),
        (["exec", "--help"], False),
        (["exec", "--worktree"], False),
        (["-C", "/other", "exec"], False),
        (["exec", "--cd=/other"], False),
        (["exec", "-C/other"], False),
        ("not a JSON array", False),
        ({"exec": True}, False),
        (["exec", 123], False),
    ],
)
def test_codex_graph_configuration_requires_a_fresh_exec(args: Any, supported: bool) -> None:
    config = {"command": "/bin/codex", "args": args}
    assert is_graph_capable_configuration(AgentRunnerType.CLI_SUBPROCESS, config) is supported


def test_build_prompt_without_api_url() -> None:
    """Without api_base_url, builder phase adds git workflow section to prompt."""
    ctx = _make_context(api_base_url=None, prompt="Original prompt")
    result = CLIAgent.build_prompt("Original prompt", ctx)
    assert "Original prompt" in result
    assert "## Git Workflow" in result
    assert "Do not run `git commit` manually" in result
    assert "auto-commits uncommitted changes" in result


def test_build_prompt_without_api_url_oversight_mode_limits_git_workflow() -> None:
    """Oversight builders get coordination-only git instructions."""
    ctx = _make_context(api_base_url=None, prompt="Original prompt", work_mode="oversight")
    result = CLIAgent.build_prompt("Original prompt", ctx)

    assert "Original prompt" in result
    assert "auto-commits allowed changes" in result
    assert "Do not edit source code, tests, dependency files" in result
    assert "commit your changes to git" not in result


def test_build_prompt_without_api_url_verifier_phase_unchanged() -> None:
    """Without api_base_url, verifier phase returns prompt unchanged (no git section)."""
    ctx = _make_context(api_base_url=None, prompt="Original prompt")
    result = CLIAgent.build_prompt("Original prompt", ctx, phase="verifying")
    assert result == "Original prompt"


def test_build_prompt_with_graph_mcp_url_mentions_graph_tools() -> None:
    ctx = _make_context(graph_mcp_url="http://localhost:8000/mcp-graph/tok1/sse")
    result = CLIAgent.build_prompt("Plan the graph", ctx)
    assert "submit_graph_patch" in result
    assert "http://localhost:8000/mcp-graph/tok1/sse" in result


def test_build_prompt_with_graph_mcp_url_mentions_clarification_tool() -> None:
    ctx = _make_context(graph_mcp_url="http://localhost:8000/mcp-graph/tok1/sse")
    ctx.available_tools = ["request_clarification"]
    result = CLIAgent.build_prompt("Build", ctx)
    assert "request_clarification" in result


def test_write_mcp_json_adds_graph_mcp_url_as_sse_server() -> None:
    agent = CLIAgent(command="claude")
    ctx = _make_context(graph_mcp_url="http://localhost:8000/mcp-graph/tok1/sse")
    import json
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = agent._write_mcp_json(  # pyright: ignore[reportPrivateUsage]
            tmp, ctx.mcp_servers or [], ctx.available_tools, ctx
        )
        config = json.loads(path.read_text())
    assert config["mcpServers"]["orchestrator-graph"] == {
        "type": "sse",
        "url": "http://localhost:8000/mcp-graph/tok1/sse",
    }


def test_write_mcp_json_graph_mcp_entry_gets_auth_env_when_auth_token_set() -> None:
    """When auth is enabled, the orchestrator-graph mount carries an env-var
    reference to the auth token (never the literal secret), matching the
    convention used for externally-configured MCP servers with auth_token_env.
    """
    agent = CLIAgent(command="claude")
    ctx = _make_context(
        graph_mcp_url="http://localhost:8000/mcp-graph/tok1/sse",
        auth_token="tok-abc123",
    )
    import json
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = agent._write_mcp_json(  # pyright: ignore[reportPrivateUsage]
            tmp, ctx.mcp_servers or [], ctx.available_tools, ctx
        )
        raw = path.read_text()
        config = json.loads(raw)

    assert config["mcpServers"]["orchestrator-graph"] == {
        "type": "sse",
        "url": "http://localhost:8000/mcp-graph/tok1/sse",
        "env": {"ORCHESTRATOR_AUTH_TOKEN": "${ORCHESTRATOR_AUTH_TOKEN}"},
    }
    # The literal secret must never be written to disk.
    assert "tok-abc123" not in raw


def test_build_prompt_with_api_url_oversight_mode_limits_workflow() -> None:
    """Graph oversight tasks retain their source-edit restrictions."""
    ctx = _make_context(
        graph_mcp_url="http://localhost:8000/mcp-graph/token/sse", work_mode="oversight"
    )
    result = CLIAgent.build_prompt("Do the thing", ctx)

    assert "Do not edit source code, tests" in result
    assert "Do not run `git commit` manually" in result
    assert "## Graph Tools" in result


def test_build_prompt_mcp_without_api_url() -> None:
    """Without api_base_url, MCP builder prompt includes git workflow section."""
    ctx = _make_context(api_base_url=None)
    result = CLIAgent.build_prompt("Original", ctx, callback_channel="mcp")
    assert "Original" in result
    assert "## Git Workflow" in result


def test_prompt_does_not_advertise_retired_task_routes() -> None:
    ctx = _make_context(
        api_base_url="http://example.com",
        graph_mcp_url="http://example.com/mcp-graph/token/sse",
    )
    prompt = CLIAgent.build_prompt("task", ctx, callback_channel="rest")
    assert "http://example.com/mcp-graph/token/sse" in prompt
    assert "/api/runs/" not in prompt
    assert "/mcp/sse" not in prompt


# --- Auth token in prompt tests ---


def test_build_prompt_rest_with_auth_token() -> None:
    """Graph MCP prompt includes auth header when auth_token is set."""
    ctx = _make_context(
        graph_mcp_url="http://localhost:8000/mcp-graph/token/sse", auth_token="tok-abc123"
    )
    result = CLIAgent.build_prompt("Do the thing", ctx, callback_channel="rest")

    assert "Authentication" in result
    assert "Authorization: Bearer ${ORCHESTRATOR_AUTH_TOKEN}" in result


def test_build_prompt_no_auth_section_without_token() -> None:
    """No auth section when auth_token is None."""
    ctx = _make_context(api_base_url="http://localhost:8000")
    result = CLIAgent.build_prompt("Do the thing", ctx, callback_channel="rest")

    assert "Authentication" not in result
    assert "Bearer" not in result


def test_build_prompt_no_auth_section_without_api_url() -> None:
    """No auth section when api_base_url is None, even if auth_token is set."""
    ctx = _make_context(api_base_url=None, auth_token="tok-abc123")
    result = CLIAgent.build_prompt("Do the thing", ctx)

    assert "Authentication" not in result
    assert "Do the thing" in result
    # Git workflow section is added but no auth section
    assert "## Git Workflow" in result


# --- Step tools tests ---


def test_build_prompt_with_available_tools() -> None:
    """When available_tools is set, prompt includes Step Tools section."""
    ctx = _make_context(graph_mcp_url="http://localhost:8000/mcp-graph/token/sse")
    ctx.available_tools = ["terminal", "file_editor"]
    result = CLIAgent.build_prompt("Do the thing", ctx)

    assert "Step Tools" in result
    assert "terminal" in result
    assert "file_editor" in result
    assert "additional tools are available" in result


def test_build_prompt_no_tools_section_when_none() -> None:
    """When available_tools is None, no Step Tools section is added."""
    ctx = _make_context(api_base_url="http://localhost:8000")
    ctx.available_tools = None
    result = CLIAgent.build_prompt("Do the thing", ctx)

    assert "Step Tools" not in result


def test_build_prompt_no_tools_section_when_empty() -> None:
    """When available_tools is empty list, no Step Tools section is added."""
    ctx = _make_context(api_base_url="http://localhost:8000")
    ctx.available_tools = []
    result = CLIAgent.build_prompt("Do the thing", ctx)

    assert "Step Tools" not in result


def test_build_prompt_available_tools_without_api_url() -> None:
    """Without a graph tool endpoint, no Step Tools section is added."""
    ctx = _make_context(api_base_url=None)
    ctx.available_tools = ["terminal", "file_editor"]
    result = CLIAgent.build_prompt("Do the thing", ctx)

    assert "Step Tools" not in result
    # But git workflow is still added for builder phase
    assert "## Git Workflow" in result


def test_build_prompt_mcp_with_available_tools() -> None:
    """Graph MCP prompt includes Step Tools section when available_tools is set."""
    ctx = _make_context(graph_mcp_url="http://localhost:8000/mcp-graph/token/sse")
    ctx.available_tools = ["browser", "grep"]
    result = CLIAgent.build_prompt("Do the thing", ctx, callback_channel="mcp")

    assert "Step Tools" in result
    assert "browser" in result
    assert "grep" in result


def test_build_prompt_verifier_with_available_tools() -> None:
    """Graph verifier prompt includes authorized Step Tools."""
    ctx = _make_context(graph_mcp_url="http://localhost:8000/mcp-graph/token/sse")
    ctx.available_tools = ["terminal", "file_editor"]
    result = CLIAgent.build_prompt("Review the code", ctx, phase="verifying")

    assert "Step Tools" in result
    assert "terminal" in result
    assert "file_editor" in result
    assert "## Graph Tools" in result
    assert "## Reviewing Code" in result


def test_build_prompt_renders_exact_typed_graph_submit_contract() -> None:
    ctx = _make_context(graph_mcp_url="http://localhost:8000/mcp-graph/token/sse")
    ctx.submission_contract = SubmissionContract(
        outputs=(
            SubmissionOutputContract(
                port="semantic_artifact",
                schema_name="SemanticArtifact",
                semantic_schema_id="plan",
                semantic_schema_version=1,
                content_json_schema={
                    "type": "object",
                    "required": ["batches"],
                    "properties": {"batches": {"type": "array"}},
                },
            ),
        )
    )

    result = CLIAgent.build_prompt("Discover the plan", ctx)

    assert "**submit**(outputs=...)" in result
    assert "A bare submit() cannot complete this node" in result
    assert '"required":["semantic_artifact"]' in result
