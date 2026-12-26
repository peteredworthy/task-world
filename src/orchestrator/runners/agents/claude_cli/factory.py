"""Factory for CLI_SUBPROCESS agents.

Extracted from ``executor._create_agent`` CLI_SUBPROCESS branch.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.config.models import NudgerConfig
from orchestrator.runners.agents.claude_cli.agent import CLIAgent
from orchestrator.runners.agents.claude_cli.codex_args import codex_cli_args
from orchestrator.runners.agents.claude_cli.parser import ClaudeStreamParser
from orchestrator.runners.agents.codex.parser import CodexStreamParser
from orchestrator.runners.errors import AgentNotAvailableError

if TYPE_CHECKING:
    from orchestrator.config.global_config import GlobalConfig


def create_cli_agent(
    agent_runner_config: dict[str, Any],
    *,
    phase: str = "building",
    nudger_config: NudgerConfig | None = None,
    global_config: GlobalConfig | None = None,
    environ: Mapping[str, str] | None = None,
    **kwargs: Any,
) -> CLIAgent:
    """Create a CLIAgent from agent_runner_config.

    Handles both ``claude`` and ``codex`` commands, selecting the appropriate
    stream parser and default CLI args for each.

    Args:
        agent_runner_config: Configuration dict from the run (command, model, etc.).
        phase: ``"building"`` or ``"verifying"``.
        nudger_config: Pre-built nudger config.  When ``None``, falls back to
            ``global_config.nudger.to_agent_runner_config()`` if available.
        global_config: Optional global config for nudger defaults.
        environ: Environment the CLI is found in and started from; defaults to
            this process's own.
        **kwargs: Ignored (for forward compatibility).

    Returns:
        A configured CLIAgent instance.
    """
    if phase == "recovering":
        raise AgentNotAvailableError(
            "cli_subprocess",
            "CLI subprocess runners do not support callback-owned recovery phases; "
            "select Codex Server or OpenHands for recovery",
        )
    command = agent_runner_config.get("command", "claude")
    model = agent_runner_config.get("model")
    callback_channel = agent_runner_config.get("callback_channel", "rest")
    poll_interval = agent_runner_config.get("poll_interval", 5.0)
    bare = bool(agent_runner_config.get("bare", False))

    # Build args based on command
    args = agent_runner_config.get("args", [])
    parser = None
    max_turns = agent_runner_config.get("max_turns", 200)
    command_name = Path(command).name
    if command_name == "claude" and not args:
        args = [
            "-p",
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if max_turns:
            args.extend(["--max-turns", str(max_turns)])
        parser = ClaudeStreamParser()
    elif command_name == "codex":
        args = codex_cli_args(args)
        if "--json" in args:
            parser = CodexStreamParser()

    # Resolve nudger config
    if nudger_config is None and global_config and global_config.nudger:
        nudger_config = global_config.nudger.to_agent_runner_config()
    return CLIAgent(
        command=command,
        args=args,
        model=model,
        callback_channel=callback_channel,
        nudger_config=nudger_config,
        poll_interval=poll_interval,
        parser=parser,
        phase=phase,
        bare=bare,
        environ=environ,
    )
