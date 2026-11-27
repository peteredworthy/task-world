"""Invocation arguments for the Codex subprocess runner."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from orchestrator.runners.errors import AgentConfigError


_CLI_ARGUMENTS = TypeAdapter(list[str])
_DEFAULT_EXEC_ARGS = ("exec", "--sandbox", "workspace-write", "--json")
_EXEC_NAMES = {"exec", "e"}
# Only needed to distinguish option values from positional subcommands.
# Codex itself validates option names and values.
_VALUE_OPTIONS = {
    "-c",
    "--config",
    "--enable",
    "--disable",
    "-m",
    "--model",
    "-p",
    "--profile",
    "-C",
    "--cd",
    "-s",
    "--sandbox",
    "-a",
    "--ask-for-approval",
    "--add-dir",
    "--local-provider",
    "--remote",
    "--remote-auth-token-env",
    "-i",
    "--image",
    "--color",
    "-o",
    "--output-last-message",
    "--output-schema",
    "--thread-source",
    "--cyber-access-program",
}


def codex_cli_args(raw: object) -> list[str]:
    """Read API array values and the settings form's JSON representation."""
    try:
        if raw is None or raw == "":
            args = []
        elif isinstance(raw, str):
            args = _CLI_ARGUMENTS.validate_json(raw, strict=True)
        else:
            args = _CLI_ARGUMENTS.validate_python(raw, strict=True)
    except ValidationError as exc:
        raise AgentConfigError(
            "cli_subprocess", "Codex args must be a JSON array of strings"
        ) from exc
    if any("\x00" in arg for arg in args):
        raise AgentConfigError("cli_subprocess", "Codex arguments cannot contain a NUL character")
    return args or list(_DEFAULT_EXEC_ARGS)


def _option_end(args: list[str]) -> int:
    return args.index("--") if "--" in args else len(args)


def _first_positional(args: list[str], start: int = 0) -> int | None:
    index = start
    while index < len(args):
        arg = args[index]
        if arg == "--":
            break
        if not arg.startswith("-") or arg == "-":
            return index
        index += 2 if arg in _VALUE_OPTIONS else 1
    return None


def codex_cli_graph_configuration_supported(config: dict[str, Any]) -> bool:
    """A graph requires a fresh local exec that consumes the execution prompt."""
    if Path(str(config.get("command", ""))).name != "codex":
        return False
    try:
        args = codex_cli_args(config.get("args"))
    except AgentConfigError:
        return False
    index = _first_positional(args)
    if index is None or args[index] not in _EXEC_NAMES:
        return False
    options = args[: _option_end(args)]
    incompatible = {"-h", "--help", "-V", "--version", "--remote", "--cd", "--worktree"}
    option_index = 0
    while option_index < len(options):
        arg = options[option_index]
        if arg.partition("=")[0] in incompatible or arg.startswith("-C"):
            return False
        option_index += 2 if arg in _VALUE_OPTIONS else 1
    if option_index > len(options):
        return False
    positional = _first_positional(args, index + 1)
    return positional is None or args[positional] not in {"resume", "fork", "review", "help"}


def _sets_sandbox(arg: str) -> bool:
    if arg.startswith(("-s", "--sandbox=")) or arg in {
        "--sandbox",
        "--dangerously-bypass-approvals-and-sandbox",
        "--approve-for-me",
    }:
        return True
    override = arg.removeprefix("--config=").removeprefix("-c").lstrip(" =")
    return override.partition("=")[0].strip() in {
        "sandbox_mode",
        "sandbox_permissions",
        "default_permissions",
    }


def codex_model_and_sandbox_args(args: list[str], model: str | None) -> list[str]:
    """Keep the runner's selected model and translate saved full-auto presets."""
    args = args or list(_DEFAULT_EXEC_ARGS)
    end = _option_end(args)
    options = args[:end]
    prompt_tail = args[end:]
    exec_index = _first_positional(options)
    is_exec = exec_index is not None and options[exec_index] in _EXEC_NAMES
    if is_exec and "--full-auto" in options:
        index = options.index("--full-auto")
        options[index : index + 1] = (
            [] if any(map(_sets_sandbox, options)) else ["--sandbox", "workspace-write"]
        )
    if model is None:
        return options + prompt_tail
    # An explicit model in the custom args and a profile-selected --model
    # would otherwise make clap reject the invocation as a duplicate option.
    index = 0
    while index < len(options):
        arg = options[index]
        if arg in {"-m", "--model"}:
            del options[index : index + 2]
        elif arg.startswith(("-m", "--model=")):
            del options[index]
        else:
            index += 1
    exec_index = _first_positional(options)
    insert_at = exec_index + 1 if is_exec and exec_index is not None else 0
    return [*options[:insert_at], "--model", model, *options[insert_at:], *prompt_tail]


def codex_graph_server_name(graph_url: str) -> str:
    """Give each execution its own Codex namespace without exposing its URL token."""
    suffix = hashlib.sha256(graph_url.encode()).hexdigest()[:12]
    return f"orchestrator_graph_{suffix}"


def codex_graph_mcp_args(args: list[str], graph_url: str, *, has_bearer: bool) -> list[str]:
    """Bind this process to the issued server without writing user or worktree config."""
    settings = [
        f"url={json.dumps(graph_url, ensure_ascii=False)}",
        "enabled=true",
        "required=true",
        'default_tools_approval_mode="approve"',
    ]
    if has_bearer:
        settings.append('bearer_token_env_var="ORCHESTRATOR_AUTH_TOKEN"')
    # Codex merges saved MCP entries field by field. A fresh name prevents a
    # saved stdio command from combining with this execution's HTTP transport.
    table = "{" + ", ".join(settings) + "}"
    override = f"mcp_servers.{codex_graph_server_name(graph_url)}={table}"
    end = _option_end(args)
    return [*args[:end], "-c", override, *args[end:]]
