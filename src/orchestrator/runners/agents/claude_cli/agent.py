"""CLI subprocess agent.

Spawns a CLI tool (e.g., claude, codex) as a subprocess, sends the prompt
to stdin, reads output from stdout, and integrates the Nudger for stuck detection.

When ``api_base_url`` is set on the ExecutionContext, the prompt is enriched
with callback instructions (REST or MCP) so the subprocess can call back to
the orchestrator.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import shutil
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from orchestrator.runners.errors import (
    AgentCancelledError,
    AgentExecutionError,
    AgentNotAvailableError,
    AgentRateLimitError,
    SubmissionRejectedError,
)
from orchestrator.runners.mcp_scope import (
    resolve_mcp_server_cwd,
    scope_mcp_servers_to_available_tools,
)
from orchestrator.runners.submission import (
    is_advisory_submission,
    is_decision_submission,
    submission_prompt_instruction,
)
from orchestrator.runners.planner_tools import GRAPH_PLANNER_TOOL_ORDER
from orchestrator.workflow import GateBlockedError
from orchestrator.git import WorktreeCommitError
from orchestrator.runners.runtime.nudger import NudgeAction, Nudger, NudgerConfig, TimeProvider
from orchestrator.runners.environment import build_agent_subprocess_env
from orchestrator.runners.agents.claude_cli.parser import ClaudeStreamParser
from orchestrator.runners.types import (
    AgentRunnerInfo,
    AgentMetadataCallback,
    AgentQuota,
    ChecklistUpdateCallback,
    CompleteRecoveryCallback,
    EscalationCallback,
    ExecutionContext,
    ExecutionMetrics,
    ExecutionResult,
    GradeCallback,
    LogLineCallback,
    RunnerRuntimeObservationCapability,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
    QuotaBucket,
    SubmitCallback,
    SubmitCallbackResult,
    submission_rejection_requires_stop,
)
from orchestrator.config.enums import AgentRunnerType
from orchestrator.state import ActionLog

if TYPE_CHECKING:
    from orchestrator.runners.runtime.monitor import AgentRunnerMonitor
    from orchestrator.runners.parsers.base import StreamParser

logger = logging.getLogger(__name__)


def is_owned_terminal_answer_stop(stop_owned: bool, returncode: int | None) -> bool:
    """Return whether an observed SIGTERM is the adapter-owned terminal stop."""
    return stop_owned and returncode in {-signal.SIGTERM, 128 + signal.SIGTERM}


def _first_api_error(lines: list[str]) -> str | None:
    """Return the first upstream API error line from readable CLI output."""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("API Error:"):
            return stripped
    return None


_CLAUDE_CODE_BASE_TOOLS = (
    "Bash",
    "Edit",
    "MultiEdit",
    "Read",
    "Write",
    "Glob",
    "Grep",
    "LS",
    "TodoWrite",
)
_CLAUDE_CODE_READ_ONLY_TOOLS = (
    "Bash",
    "Read",
    "Glob",
    "Grep",
    "LS",
)
_CLAUDE_CODE_KNOWN_BUILTIN_TOOLS = frozenset(
    {
        *_CLAUDE_CODE_BASE_TOOLS,
        *_CLAUDE_CODE_READ_ONLY_TOOLS,
        "AskUserQuestion",
        "BashOutput",
        "CronCreate",
        "CronDelete",
        "CronList",
        "EnterPlanMode",
        "Exit",
        "ExitPlanMode",
        "KillBash",
        "NotebookEdit",
        "NotebookRead",
        "PushNotification",
        "RemoteTrigger",
        "ScheduleWakeup",
        "Task",
        "TodoRead",
        "ToolSearch",
        "WebFetch",
        "WebSearch",
    }
)


def _has_flag(args: list[str], flag: str) -> bool:
    """Return whether a CLI flag appears as ``--flag`` or ``--flag=value``."""
    return any(arg == flag or arg.startswith(f"{flag}=") for arg in args)


def _claude_tools_arg(
    available_tools: list[str] | None = None,
    *,
    read_only: bool = False,
) -> str:
    """Build the Claude Code built-in tool allowlist for subprocess runs."""
    base_tools = _CLAUDE_CODE_READ_ONLY_TOOLS if read_only else _CLAUDE_CODE_BASE_TOOLS
    tools: list[str] = list(base_tools)
    for tool_name in available_tools or []:
        if tool_name in _CLAUDE_CODE_KNOWN_BUILTIN_TOOLS and tool_name not in tools:
            tools.append(tool_name)
    return ",".join(tools)


class _DefaultTimeProvider:
    """Default time provider using UTC."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class CLIAgent:
    """Agent that runs CLI tools as a subprocess.

    Sends the prompt to stdin and reads output from stdout.
    Integrates Nudger for stuck detection: if no output for a configured
    duration, the agent is nudged via stdin. After max nudges, it is killed.

    Configuration:
        To use global nudger settings from ~/.orchestrator/config.yaml:

            from orchestrator.config.global_config import load_global_config

            global_cfg = load_global_config()
            agent = CLIAgent(
                command="claude",
                nudger_config=global_cfg.nudger.to_agent_runner_config(),
            )
    """

    def __init__(
        self,
        command: str,
        args: list[str] | None = None,
        model: str | None = None,
        callback_channel: str = "rest",
        phase: str = "building",
        stdin_mode: str = "close",
        nudger_config: NudgerConfig | None = None,
        time_provider: TimeProvider | None = None,
        poll_interval: float = 5.0,
        parser: StreamParser | None = None,
        runner_monitor: AgentRunnerMonitor | None = None,
        run_id: str | None = None,
        bare: bool = False,
        subprocess_factory: Callable[..., Awaitable[asyncio.subprocess.Process]] | None = None,
        max_commit_fix_attempts: int = 2,
        terminal_answer_stop_timeout: float = 180.0,
    ) -> None:
        self._command = command
        base_args = list(args or [])
        if model is not None:
            if Path(command).name == "codex" and "exec" in base_args:
                exec_index = base_args.index("exec") + 1
                base_args = [
                    *base_args[:exec_index],
                    "--model",
                    model,
                    *base_args[exec_index:],
                ]
            else:
                base_args = ["--model", model, *base_args]
        self._args = base_args
        self._callback_channel = callback_channel
        self._phase = phase
        self._stdin_mode = stdin_mode
        self._nudger_config = nudger_config or NudgerConfig()
        self._time_provider = time_provider or _DefaultTimeProvider()
        self._poll_interval = poll_interval
        self._cancelled = False
        self._terminal_answer_requested = False
        self._terminal_answer_stop_owned = False
        self._terminal_answer_stop_timed_out = False
        if not 0 < terminal_answer_stop_timeout <= 180.0:
            raise ValueError("terminal_answer_stop_timeout must be in (0, 180]")
        self._terminal_answer_stop_timeout = terminal_answer_stop_timeout
        self._terminal_answer_stop_task: asyncio.Task[None] | None = None
        self._active_execution_id: str | None = None
        self._close_request_id: str | None = None
        self._close_delivery: RunnerExecutionCloseDelivery | None = None
        self._process: asyncio.subprocess.Process | None = None
        # Each spawned CLI process (initial turn and repair turns) reports its
        # PID so a restarted server can stop one that outlived it.
        self._on_agent_metadata: AgentMetadataCallback | None = None
        self._parser = parser
        self._runner_monitor = runner_monitor
        self._run_id = run_id
        self._bare = bare
        # Injectable so execute() is testable without a real subprocess (no mocks).
        self._subprocess_factory = subprocess_factory or asyncio.create_subprocess_exec
        # Bounded re-prompt attempts when the post-exit submit hits the pre-commit
        # gate (ruff/pyright/tests). One-shot runners cannot feed back in-session
        # like the codex app-server (8f62b04c), so we re-spawn with the hook output.
        self._max_commit_fix_attempts = max_commit_fix_attempts

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name=self._command,
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="host_process",
                reason="CLI runner reports the exact host subprocess PID at startup",
            ),
        )

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_process",
            observation="process_exit",
        )

    @staticmethod
    def build_prompt(
        prompt: str,
        context: ExecutionContext,
        callback_channel: str = "rest",
        phase: str = "building",
    ) -> str:
        """Enrich the prompt with callback instructions when api_base_url is set.

        Args:
            prompt: The original prompt text.
            context: Execution context with run/task IDs and optional API base URL.
            callback_channel: ``"rest"`` for REST API instructions, ``"mcp"``
                for MCP SSE connection instructions.
            phase: ``"building"`` for builder instructions, ``"verifying"``
                for verifier instructions.
        """
        # Git workflow instructions for builder phase. The orchestrator commits
        # on submit, so agents should inspect git state but not make commits.
        git_section = ""
        if phase == "building":
            if context.work_mode == "oversight":
                git_section = (
                    "\n\n## Git Workflow\n"
                    "Do not run `git commit` manually; the orchestrator auto-commits "
                    "allowed changes when you submit.\n"
                    "- Allowed paths are task-requested documentation/metadata such as "
                    "`docs/super-parent/`\n"
                    "- Do not edit source code, tests, dependency files, lockfiles, "
                    "or UI files during oversight tasks\n"
                    "- If implementation changes seem required, record the need in oversight "
                    "state, request clarification, or escalate instead\n"
                    "- ALWAYS use `git --no-pager` for git commands that produce output\n"
                    "  (e.g. `git --no-pager diff`, `git --no-pager log`, `git --no-pager show`)\n"
                    "- Commit conventions: use imperative mood, e.g. 'Record child evidence' "
                    "not 'Recorded child evidence'\n"
                )
            else:
                git_section = (
                    "\n\n## Git Workflow\n"
                    "Do not run `git commit` manually; the orchestrator auto-commits "
                    "uncommitted changes when you submit.\n"
                    "- Use `git status` and `git diff` only to inspect your changes before submitting\n"
                    "- ALWAYS use `git --no-pager` for git commands that produce output\n"
                    "  (e.g. `git --no-pager diff`, `git --no-pager log`, `git --no-pager show`)\n"
                )

        decision_submission = is_decision_submission(context.submission_contract)
        advisory_submission = is_advisory_submission(context.submission_contract)
        graph_tools_section = ""
        if (
            context.graph_mcp_url is not None
            and not decision_submission
            and not advisory_submission
        ):
            graph_tool_names = ", ".join(
                [
                    name
                    for name in GRAPH_PLANNER_TOOL_ORDER
                    if context.available_tools is None or name in context.available_tools
                ]
                + (
                    ["request_clarification"]
                    if context.available_tools is not None
                    and "request_clarification" in context.available_tools
                    else []
                )
            )
            graph_tools_section = (
                "\n\n## Graph Tools\n"
                "You are connected to an orchestrator-graph MCP server exposing "
                f"these authorized graph tools: {graph_tool_names}. Use "
                "them directly as native tool calls — prefer the macro tools; use "
                "submit_graph_patch with raw ops only when no macro expresses the "
                "mutation you need. The MCP endpoint for this execution is "
                f"{context.graph_mcp_url}."
            )

        typed_submit_section = ""
        if (
            context.submission_contract is not None
            and context.submission_contract.requires_arguments
        ):
            typed_submit_section = (
                "\n\n## Required Typed Completion\n"
                + submission_prompt_instruction(context.submission_contract)
                + "\nUse the orchestrator-graph MCP submit tool with exactly this payload shape. "
                "A bare submit() cannot complete this node."
            )

        if advisory_submission:
            return (
                prompt
                + "\n\n## Required Advisory Submission\n"
                + "Review the supplied failure or appeal evidence and return only an advisory recovery plan. "
                + "The runtime owns lifecycle state and graph changes; do not call checklist, recovery, or graph-mutation tools.\n"
                + submission_prompt_instruction(context.submission_contract)
                + "\nUse the orchestrator-graph MCP submit tool once."
            )

        if decision_submission:
            return (
                prompt
                + "\n\n## Required Decision Answer\n"
                + "Use the supplied question, bounded evidence, and available choices. "
                "Return only the authored answer; the runtime owns graph construction and "
                "completion bookkeeping.\n"
                + submission_prompt_instruction(context.submission_contract)
                + "\nUse the orchestrator-graph MCP submit tool once. No constructor, raw "
                "patch, checklist, or separate finalization call is required."
            )

        if phase == "recovering":
            if context.api_base_url is None:
                return prompt + (
                    "\n\n## Recovery Unavailable\n"
                    "This CLI execution has no durable recovery callback channel."
                )
            base = context.api_base_url.rstrip("/")
            if callback_channel == "mcp":
                action = (
                    f"Call **orchestrator_complete_recovery**('{context.run_id}', "
                    f"'{context.task_id}', outcome, notes) exactly once."
                )
            else:
                action = (
                    f"POST {base}/api/runs/{context.run_id}/tasks/{context.task_id}/complete-recovery "
                    'with body {"outcome": "retry|skip|abandon", "notes": "..."} exactly once.'
                )
            return (
                prompt
                + "\n\n## Orchestrator Integration (Recovery)\n"
                + "Do not implement changes, update the checklist, grade, or submit. "
                + action
            )

        if context.api_base_url is None:
            return prompt + git_section + graph_tools_section + typed_submit_section

        base = context.api_base_url.rstrip("/")

        if phase == "verifying":
            return CLIAgent._build_verifier_prompt(prompt, context, base, callback_channel)

        first_workflow_step = (
            "Perform only oversight/documentation/API operations for each requirement. "
            "Do not implement source or test changes."
            if context.work_mode == "oversight"
            else "Implement each requirement listed above."
        )
        workflow_section = (
            f"\n\n## Orchestrator Integration\n"
            f"You are connected to an orchestrator that tracks your progress.\n"
            f"Run ID: {context.run_id}, Task ID: {context.task_id}\n\n"
            f"### Required Workflow\n"
            f"1. {first_workflow_step}\n"
            f"2. After completing each requirement, report it as 'done' "
            f"using the requirement ID exactly as listed "
            f"(for numeric IDs, R1/R-01/1 are all accepted).\n"
            f"3. Once ALL requirements are addressed, submit your work.\n"
            f"4. All CRITICAL requirements must be 'done' before submission succeeds.\n"
            f"   Valid statuses: done, blocked, not_applicable\n"
        )

        if callback_channel == "mcp":
            api_section = (
                f"{workflow_section}\n"
                f"### MCP Server Connection\n"
                f"Connect to: {base}/mcp/sse\n\n"
                f"### Available MCP Tools\n"
                f"- **orchestrator_get_requirements**(run_id, task_id)\n"
                f"  Returns all checklist items with current status and grades.\n"
                f"- **orchestrator_update_checklist**(run_id, task_id, req_id, status, note?)\n"
                f"  Mark a requirement as done/blocked/not_applicable.\n"
                f"  Example: orchestrator_update_checklist('{context.run_id}', "
                f"'{context.task_id}', 'R1', 'done')\n"
                f"- **orchestrator_request_clarification**(run_id, task_id, questions)\n"
                f"  Request clarification from the human. Task will pause until answered.\n"
                f"  Each question must be clear to someone who cannot see planning artifacts:\n"
                f"  context should say 'Parent needed:', 'Child did:', and "
                f"'Decision needed:'. Explain internal IDs in human terms.\n"
                f"  For finite choices, use question_type='single_select' or 'multi_select' "
                f"and put the actual choices in options. Do not put a/b/c choices in "
                f"a free_text question.\n"
                f"  Example: orchestrator_request_clarification('{context.run_id}', "
                f'\'{context.task_id}\', [{{"question": "How should the parent handle '
                f'the child result?", "context": "Parent needed: decide whether to '
                f"accept a child slice. Child did: produced valid evidence but did not "
                f"reproduce the reported bug. Decision needed: choose the next parent "
                f'action.", "question_type": "single_select", "options": ['
                f'"Accept the child evidence and resolve the target", '
                f'"Require more reproduction paths before resolving it", '
                f'"Reject this child and replan the slice"], "required": true}}])\n'
                f"- **orchestrator_escalate_requirement**(run_id, task_id, requirement_id, reason)\n"
                f"  Flag a requirement as unfulfillable. Pauses run for human review.\n"
                f"- **orchestrator_submit**(run_id, task_id)\n"
                f"  Submit your work for verification. "
                f"All CRITICAL items must be 'done' first."
            )
        else:
            api_section = (
                f"{workflow_section}\n"
                f"### REST API Endpoints\n"
                f"Base URL: {base}\n\n"
                f"**Get current checklist status:**\n"
                f"  GET {base}/api/runs/{context.run_id}/tasks/{context.task_id}\n\n"
                f"**Mark a requirement done:**\n"
                f"  PATCH {base}/api/runs/{context.run_id}/tasks/{context.task_id}"
                f"/checklist/{{req_id}}\n"
                f'  Body: {{"status": "done"}}\n'
                f'  Example: PATCH .../checklist/R1 with body {{"status": "done"}}\n'
                f"  (For numeric IDs, R1/R-01/1 are accepted.)\n\n"
                f"**Escalate a requirement (flag as unfulfillable, pauses run):**\n"
                f"  POST {base}/api/runs/{context.run_id}/tasks/{context.task_id}/escalate\n"
                f'  Body: {{"requirement_id": "R1", "reason": "explanation"}}\n\n'
                f"**Submit for verification (after all requirements addressed):**\n"
                f"  POST {base}/api/runs/{context.run_id}/tasks/{context.task_id}/submit"
            )

        if context.auth_token:
            if callback_channel == "mcp":
                api_section += (
                    "\n\n## Authentication\n"
                    "Include the following header when connecting to the MCP server:\n"
                    "Authorization: Bearer ${ORCHESTRATOR_AUTH_TOKEN}"
                )
            else:
                api_section += (
                    "\n\n## Authentication\n"
                    "Include the following header with all API requests:\n"
                    "Authorization: Bearer ${ORCHESTRATOR_AUTH_TOKEN}"
                )

        # Add step-level tool hints
        if context.available_tools:
            tools_section = (
                "\n\n## Step Tools\nThe following additional tools are available for this step:\n"
            )
            for tool_name in context.available_tools:
                tools_section += f"- {tool_name}\n"
            api_section += tools_section

        # Add external MCP server info
        if context.mcp_servers:
            display_mcp_servers = (
                scope_mcp_servers_to_available_tools(
                    context.mcp_servers,
                    context.available_tools,
                    phase=("recovering" if phase == "recovering" else "building"),
                )
                or context.mcp_servers
            )
            mcp_section = (
                "\n\n## External MCP Servers\n"
                "The following external MCP servers are configured for this Claude session. "
                "Use the registered MCP tools exposed in your tool list when available; do "
                "not call raw MCP SSE/message endpoints with curl unless no MCP tool is "
                "registered.\n"
            )
            for mcp in display_mcp_servers:
                if mcp.url:
                    mcp_section += f"- **{mcp.name}**: {mcp.url}\n"
                elif mcp.command:
                    cmd_str = f"{mcp.command} {' '.join(mcp.args or [])}"
                    mcp_section += f"- **{mcp.name}**: (stdio) {cmd_str}\n"
            api_section += mcp_section

        return prompt + git_section + api_section + graph_tools_section + typed_submit_section

    @staticmethod
    def _build_verifier_prompt(
        prompt: str,
        context: ExecutionContext,
        base: str,
        callback_channel: str,
    ) -> str:
        """Build verifier-specific callback instructions."""
        if context.work_mode == "oversight":
            git_review_section = (
                "\n\n## Reviewing Oversight Artifacts\n"
                "Use these commands only to inspect committed oversight documentation or metadata:\n"
                "- `git --no-pager show HEAD --stat` — which files changed\n"
                "- `git --no-pager show HEAD -- docs/super-parent` — oversight artifacts\n"
                "Do not require source, test, dependency, lockfile, migration, or UI edits for "
                "oversight tasks. Grade the recorded decision, escalation, or replan path.\n"
                "Never run bare `git diff` or `git show` without --no-pager.\n"
            )
            first_workflow_step = (
                "Review the oversight artifacts, orchestrator state updates, and evidence decisions "
                "made by the builder."
            )
        else:
            git_review_section = (
                "\n\n## Reviewing Code\n"
                "Use these commands to inspect the builder's changes:\n"
                "- `git --no-pager log --oneline -10` — recent commits\n"
                "- `git --no-pager diff HEAD~1 -- <file>` — diff for a specific file\n"
                "- `git --no-pager show HEAD --stat` — which files changed\n"
                "- `git --no-pager show HEAD -- <file>` — full diff for one file\n"
                "IMPORTANT: Always use `git --no-pager` (or pipe through `| head -100`)\n"
                "to prevent interactive pagers from blocking your terminal.\n"
                "Never run bare `git diff` or `git show` without --no-pager.\n"
            )
            first_workflow_step = "Review the code changes made by the builder."

        workflow_section = (
            f"\n\n## Orchestrator Integration (Verifier)\n"
            f"You are connected to an orchestrator. Your role is to VERIFY the builder's work.\n"
            f"Run ID: {context.run_id}, Task ID: {context.task_id}\n\n"
            f"### Required Workflow\n"
            f"1. {first_workflow_step}\n"
            f"2. Grade EVERY requirement using the grading tool.\n"
            f"3. After grading all requirements, complete the verification.\n"
            f"4. Grades: A (excellent), B (good), C (adequate), D (poor), F (failing)\n"
        )

        if callback_channel == "mcp":
            api_section = (
                f"{workflow_section}\n"
                f"### MCP Server Connection\n"
                f"Connect to: {base}/mcp/sse\n\n"
                f"### Available MCP Tools\n"
                f"- **orchestrator_get_requirements**(run_id, task_id)\n"
                f"  Returns all checklist items with current status.\n"
                f"- **orchestrator_set_grade**(run_id, task_id, req_id, grade, grade_reason?)\n"
                f"  Set a grade on a requirement.\n"
                f"  Example: orchestrator_set_grade('{context.run_id}', "
                f"'{context.task_id}', 'R1', 'A', 'Well implemented')\n"
                f"- **orchestrator_submit**(run_id, task_id)\n"
                f"  Complete the verification after grading all requirements."
            )
        else:
            api_section = (
                f"{workflow_section}\n"
                f"### REST API Endpoints\n"
                f"Base URL: {base}\n\n"
                f"**Get current checklist status:**\n"
                f"  GET {base}/api/runs/{context.run_id}/tasks/{context.task_id}\n\n"
                f"**Set grade on a requirement:**\n"
                f"  PUT {base}/api/runs/{context.run_id}/tasks/{context.task_id}"
                f"/checklist/{{req_id}}/grade\n"
                f'  Body: {{"grade": "A", "grade_reason": "Well implemented"}}\n\n'
                f"**Complete verification (after grading all requirements):**\n"
                f"  POST {base}/api/runs/{context.run_id}/tasks/{context.task_id}"
                f"/complete-verification"
            )

        if context.auth_token:
            api_section += (
                "\n\n## Authentication\n"
                "Include the following header with all requests:\n"
                "Authorization: Bearer ${ORCHESTRATOR_AUTH_TOKEN}"
            )

        # Add step-level tool hints
        if context.available_tools:
            tools_section = (
                "\n\n## Step Tools\nThe following additional tools are available for this step:\n"
            )
            for tool_name in context.available_tools:
                tools_section += f"- {tool_name}\n"
            api_section += tools_section

        # Add external MCP server info
        if context.mcp_servers:
            display_mcp_servers = (
                scope_mcp_servers_to_available_tools(
                    context.mcp_servers,
                    context.available_tools,
                    phase="verifying",
                )
                or context.mcp_servers
            )
            mcp_section = (
                "\n\n## External MCP Servers\n"
                "The following external MCP servers are configured for this Claude session. "
                "Use the registered MCP tools exposed in your tool list when available; do "
                "not call raw MCP SSE/message endpoints with curl unless no MCP tool is "
                "registered.\n"
            )
            for mcp in display_mcp_servers:
                if mcp.url:
                    mcp_section += f"- **{mcp.name}**: {mcp.url}\n"
                elif mcp.command:
                    cmd_str = f"{mcp.command} {' '.join(mcp.args or [])}"
                    mcp_section += f"- **{mcp.name}**: (stdio) {cmd_str}\n"
            api_section += mcp_section

        return prompt + git_review_section + api_section

    def _write_mcp_json(
        self,
        working_dir: str,
        mcp_servers: list[Any],
        available_tools: list[str] | None = None,
        context: ExecutionContext | None = None,
    ) -> Path:
        """Write a generated MCP config for Claude Code subprocesses.

        Args:
            working_dir: Directory path where `.orchestrator/mcp.json` will be written.
            mcp_servers: List of MCPServerConfig objects.
            available_tools: Explicit task tools used to scope orchestrator MCP exposure.
            context: Execution context, used to add the per-execution graph MCP
                endpoint (when set) as an additional SSE server for `claude` commands.
        """
        scoped_mcp_servers = scope_mcp_servers_to_available_tools(
            mcp_servers,
            available_tools,
            phase=(
                "verifying"
                if self._phase == "verifying"
                else "recovering"
                if self._phase == "recovering"
                else "building"
            ),
            excluded_tools=(
                frozenset({"orchestrator_request_clarification"})
                if context is not None and context.graph_mcp_url is not None
                else frozenset()
            ),
        )
        mcp_config: dict[str, Any] = {"mcpServers": {}}
        for mcp in scoped_mcp_servers or []:
            server_entry: dict[str, Any] = {}
            if mcp.url:
                server_entry["type"] = "sse"
                server_entry["url"] = mcp.url
            elif mcp.command:
                server_entry["command"] = mcp.command
                if mcp.args:
                    server_entry["args"] = mcp.args
                resolved_cwd = resolve_mcp_server_cwd(mcp, working_dir)
                if resolved_cwd:
                    server_entry["cwd"] = resolved_cwd
            if mcp.env:
                server_entry["env"] = dict(mcp.env)
            if mcp.auth_token_env:
                # Pass env var reference, not the actual token
                server_entry["env"] = server_entry.get("env", {})
                server_entry["env"][mcp.auth_token_env] = f"${{{mcp.auth_token_env}}}"
            mcp_config["mcpServers"][mcp.name] = server_entry

        if (
            context is not None
            and context.graph_mcp_url is not None
            and Path(self._command).name == "claude"
        ):
            graph_entry: dict[str, Any] = {
                "type": "sse",
                "url": context.graph_mcp_url,
            }
            if context.auth_token:
                # Pass env var reference, not the actual token
                graph_entry["env"] = {"ORCHESTRATOR_AUTH_TOKEN": "${ORCHESTRATOR_AUTH_TOKEN}"}
            mcp_config["mcpServers"]["orchestrator-graph"] = graph_entry

        mcp_json_path = self._mcp_json_path(working_dir)
        mcp_json_path.parent.mkdir(parents=True, exist_ok=True)
        mcp_json_path.write_text(json.dumps(mcp_config, indent=2))
        return mcp_json_path

    @staticmethod
    def _mcp_json_path(working_dir: str) -> Path:
        """Return the MCP config path used for Claude CLI subprocesses."""
        return Path(working_dir) / ".orchestrator" / "mcp.json"

    def _args_with_mcp_config(
        self,
        mcp_json_path: Path | None,
        available_tools: list[str] | None = None,
    ) -> list[str]:
        """Return Claude CLI args with explicit tool and MCP scoping."""
        if Path(self._command).name != "claude":
            return list(self._args)

        args = list(self._args)

        if self._bare and not _has_flag(args, "--bare"):
            args.append("--bare")
        if not _has_flag(args, "--tools"):
            args.extend(
                [
                    "--tools",
                    _claude_tools_arg(
                        available_tools,
                        read_only=self._phase == "verifying",
                    ),
                ]
            )
        if not _has_flag(args, "--disable-slash-commands"):
            args.append("--disable-slash-commands")
        if not self._bare and not _has_flag(args, "--setting-sources"):
            args.extend(["--setting-sources", "project,local"])
        if not _has_flag(args, "--chrome") and not _has_flag(args, "--no-chrome"):
            args.append("--no-chrome")

        has_mcp_config = _has_flag(args, "--mcp-config")
        if mcp_json_path is not None and not has_mcp_config:
            args.extend(["--mcp-config", str(mcp_json_path)])
            has_mcp_config = True
        if has_mcp_config and not _has_flag(args, "--strict-mcp-config"):
            args.append("--strict-mcp-config")

        return args

    async def _notify_agent_died(
        self,
        context: ExecutionContext,
        *,
        exit_code: int | None,
        reason: str,
    ) -> None:
        if self._runner_monitor is None or self._run_id is None:
            return
        try:
            await self._runner_monitor.on_agent_died(
                run_id=self._run_id,
                agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
                exit_code=exit_code,
                reason=reason,
                pause_run=False,
                task_id=context.task_id,
            )
        except Exception as exc:
            logger.warning("Failed to notify monitor of agent death: %s", exc)

    async def _read_main_output(
        self,
        context: ExecutionContext,
        nudger: Nudger,
        on_output: LogLineCallback | None,
    ) -> list[str]:
        """Drain one CLI process while applying cancellation and stuck policy."""
        process = self._process
        if process is None:
            raise AgentExecutionError("cli_subprocess", "subprocess was not started")
        output_lines: list[str] = []
        batch_buffer: list[str] = []
        raw_buf = b""
        while True:
            if self._cancelled:
                process.terminate()
                raise AgentCancelledError("cli_subprocess")
            if process.stdout is None:
                break
            try:
                chunk = await asyncio.wait_for(
                    process.stdout.read(64 * 1024),
                    timeout=self._poll_interval,
                )
            except TimeoutError:
                action = nudger.check()
                if action == NudgeAction.KILL:
                    process.terminate()
                    if batch_buffer and on_output:
                        await on_output(batch_buffer)
                    await self._notify_agent_died(
                        context,
                        exit_code=None,
                        reason=f"agent_stuck_killed_after_{nudger.nudge_count}_nudges",
                    )
                    raise AgentExecutionError(
                        "cli_subprocess",
                        f"Agent stuck after {nudger.nudge_count} nudges, killed",
                    )
                if action == NudgeAction.NUDGE:
                    message = nudger.record_nudge()
                    output_lines.append(f"[nudge #{nudger.nudge_count}] {message}")
                    if self._stdin_mode == "open" and process.stdin is not None:
                        try:
                            process.stdin.write((message + "\n").encode())
                            await process.stdin.drain()
                        except (BrokenPipeError, ConnectionResetError, RuntimeError):
                            pass
                continue
            if not chunk:
                if raw_buf:
                    line = raw_buf.decode(errors="replace").rstrip()
                    if line:
                        output_lines.append(line)
                        batch_buffer.append(line)
                        if self._parser is not None:
                            self._parser.parse_line(line)
                break
            raw_buf += chunk
            nudger.record_output()
            while b"\n" in raw_buf:
                line_bytes, raw_buf = raw_buf.split(b"\n", 1)
                line = line_bytes.decode(errors="replace").rstrip()
                output_lines.append(line)
                batch_buffer.append(line)
                if self._parser is not None:
                    self._parser.parse_line(line)
                if len(batch_buffer) >= 20 and on_output:
                    await on_output(batch_buffer)
                    batch_buffer = []
        if batch_buffer and on_output:
            await on_output(batch_buffer)
        return output_lines

    def _finalize_action_output(
        self,
        context: ExecutionContext,
        output_lines: list[str],
    ) -> tuple[ActionLog | None, list[str]]:
        if self._parser is None:
            return None, output_lines
        action_log = self._parser.finalize()
        final_output_lines = output_lines
        readable = self._parser.get_readable_text()
        if readable.strip():
            final_output_lines = readable.split("\n")
        if action_log.session_id and context.working_dir:
            from orchestrator.runners.agents.claude_cli.subagents import load_sub_agents

            sub_agents = load_sub_agents(context.working_dir, action_log.session_id)
            if sub_agents:
                action_log.sub_agents = sub_agents
                for sub_agent in sub_agents:
                    action_log.sub_agent_gen_ai_usage_input_tokens += (
                        sub_agent.gen_ai_usage_input_tokens
                    )
                    action_log.sub_agent_gen_ai_usage_output_tokens += (
                        sub_agent.gen_ai_usage_output_tokens
                    )
                    action_log.sub_agent_gen_ai_usage_cache_read_input_tokens += (
                        sub_agent.gen_ai_usage_cache_read_input_tokens
                    )
                    action_log.sub_agent_gen_ai_usage_cache_creation_input_tokens += (
                        sub_agent.gen_ai_usage_cache_creation_input_tokens
                    )
        return action_log, final_output_lines

    async def _watch_terminal_answer_stop(
        self,
        process: asyncio.subprocess.Process,
    ) -> None:
        """Escalate an owned decision stop at the exact bounded deadline."""
        try:
            await asyncio.wait_for(
                asyncio.shield(process.wait()),
                timeout=self._terminal_answer_stop_timeout,
            )
        except TimeoutError:
            self._terminal_answer_stop_timed_out = True
            if process.returncode is None:
                process.kill()
            try:
                await asyncio.wait_for(asyncio.shield(process.wait()), timeout=5.0)
            except TimeoutError:
                logger.error("CLI process did not drain after terminal-answer SIGKILL")

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: ChecklistUpdateCallback,
        on_submit: SubmitCallback,
        on_output: LogLineCallback | None = None,
        on_grade: GradeCallback | None = None,
        on_agent_metadata: AgentMetadataCallback | None = None,
        on_escalation: EscalationCallback | None = None,
        on_complete_recovery: CompleteRecoveryCallback | None = None,
    ) -> ExecutionResult:
        """Execute the CLI tool with the given context."""
        if self._phase == "recovering" or on_complete_recovery is not None:
            raise AgentNotAvailableError(
                "cli_subprocess",
                "CLI subprocess runners do not support callback-owned recovery phases; "
                "select Codex Server or OpenHands for recovery",
            )
        path = shutil.which(self._command)
        if path is None:
            raise AgentNotAvailableError(
                "cli_subprocess",
                f"{self._command} not found in PATH",
            )

        if self._cancelled:
            raise AgentCancelledError("cli_subprocess")
        self._terminal_answer_requested = False
        self._terminal_answer_stop_owned = False
        self._terminal_answer_stop_timed_out = False
        self._active_execution_id = context.execution_id
        self._close_request_id = None
        self._close_delivery = None
        self._terminal_answer_stop_task = None

        nudger = Nudger(self._nudger_config, self._time_provider)
        enriched_prompt = self.build_prompt(
            context.prompt,
            context,
            self._callback_channel,
            self._phase,
        )

        try:
            # Build a clean environment for the child process.
            # Remove CLAUDECODE so that nested `claude` invocations don't
            # refuse to start with "cannot be launched inside another session".
            child_env = build_agent_subprocess_env(
                base_env={k: v for k, v in os.environ.items() if k != "CLAUDECODE"},
                run_worktree=context.working_dir,
                expected_run_branch=context.expected_git_branch,
            )

            # Pass auth token via environment variable if present
            if context.auth_token:
                child_env["ORCHESTRATOR_AUTH_TOKEN"] = context.auth_token

            # Write a generated MCP config and pass it explicitly. Keep it under
            # .orchestrator/ so project/user MCP discovery does not treat it as
            # repository configuration.
            mcp_json_path: Path | None = None
            if Path(self._command).name == "claude" or context.mcp_servers:
                mcp_json_path = self._write_mcp_json(
                    context.working_dir,
                    context.mcp_servers or [],
                    context.available_tools,
                    context,
                )

            cmd = [path, *self._args_with_mcp_config(mcp_json_path, context.available_tools)]

            self._process = await self._subprocess_factory(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=context.working_dir,
                env=child_env,
                limit=8 * 1024 * 1024,  # 8MB transport buffer (backpressure only)
            )

            agent_pid = self._process.pid
            self._on_agent_metadata = on_agent_metadata
            await self._report_process_metadata(self._process)

            # Send prompt to stdin
            if self._process.stdin is not None:
                try:
                    self._process.stdin.write(enriched_prompt.encode())
                    self._process.stdin.write(b"\n")
                    await self._process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError, ConnectionError, RuntimeError):
                    pass  # Process exited before we finished writing — that's fine
                    # RuntimeError covers uvloop's WriteUnixTransport closed error
                if self._stdin_mode == "close":
                    self._process.stdin.close()

            output_lines = await self._read_main_output(context, nudger, on_output)

            await self._process.wait()

            stop_task = self._terminal_answer_stop_task
            if stop_task is not None:
                await cast(asyncio.Task[None], stop_task)

            owned_terminal_stop = (
                is_owned_terminal_answer_stop(
                    self._terminal_answer_stop_owned,
                    self._process.returncode,
                )
                and not self._terminal_answer_stop_timed_out
            )
            success = self._process.returncode == 0 or owned_terminal_stop

            # If process exited with non-zero code (failure), log death event
            # (don't pause — let error propagate to _run_loop)
            if not success:
                await self._notify_agent_died(
                    context,
                    exit_code=self._process.returncode,
                    reason=(
                        "terminal_answer_stop_timeout"
                        if self._terminal_answer_stop_timed_out
                        else "agent_exit_failure"
                    ),
                )

            # Finalize parser to get structured action log
            action_log, final_output_lines = self._finalize_action_output(context, output_lines)

            # Detect rate-limit: the CLI returned a limit message instead of
            # doing work.  Raise before any retry logic can consume a slot.
            if action_log and action_log.rate_limit_hit:
                raise AgentRateLimitError(
                    agent_runner_type="cli_subprocess",
                    session_id=action_log.session_id,
                    resets_at=action_log.rate_limit_resets_at,
                )

            # If process completed successfully, submit for verification
            # This triggers the workflow to move from BUILDING to VERIFYING.
            #
            # The post-exit submit runs the pre-commit gate (ruff/pyright/tests).
            # A one-shot runner cannot bounce that failure back into a live session
            # the way the codex app-server does (8f62b04c), so on a WorktreeCommitError
            # we re-spawn the agent with the hook output as a fix prompt and retry the
            # submit, bounded by max_commit_fix_attempts. The worktree persists between
            # spawns, so the agent fixes its own changes in place. Only the
            # currently-fatal commit-gate path is affected; the success path is unchanged.
            if success and not (
                context.submission_contract is not None
                and context.submission_contract.requires_arguments
            ):
                fix_lines = await self._submit_with_bounded_correction(
                    on_submit=on_submit,
                    cmd=cmd,
                    child_env=child_env,
                    working_dir=context.working_dir,
                    on_output=on_output,
                )
                final_output_lines = [*final_output_lines, *fix_lines]
                if fix_lines and self._parser is not None:
                    action_log = self._parser.finalize()

            # Build a meaningful error message when the process failed.
            # Prefer the structured exit_subtype from the result event over the
            # raw exit code, which is always "1" and tells the user nothing.
            error: str | None = None
            if self._terminal_answer_stop_timed_out:
                error = (
                    "Owned terminal-answer stop exceeded "
                    f"{self._terminal_answer_stop_timeout:g}s and was killed"
                )
            elif self._process.returncode != 0 and not owned_terminal_stop:
                exit_subtype = action_log.exit_subtype if action_log else ""
                api_error = _first_api_error(final_output_lines)
                if api_error:
                    error = api_error
                elif exit_subtype and exit_subtype not in ("success", ""):
                    # Map well-known subtypes to human-readable messages
                    _SUBTYPE_MESSAGES = {
                        "error_max_turns": "Agent hit the max-turns limit without completing",
                        "error_during_tool_use": "Agent failed during tool use",
                    }
                    readable = _SUBTYPE_MESSAGES.get(exit_subtype, f"Agent exited: {exit_subtype}")
                    error = f"{readable} (exit code {self._process.returncode})"
                else:
                    error = f"Process exited with code {self._process.returncode}"

            return ExecutionResult(
                success=success,
                error=error,
                metrics=ExecutionMetrics(),
                agent_metadata={"pid": agent_pid} if agent_pid else {},
                output_lines=final_output_lines,
                action_log=action_log,
                gen_ai_response_finish_reasons=(
                    self._parser.finish_reasons
                    if isinstance(self._parser, ClaudeStreamParser)
                    else []
                ),
                completion_cause=(
                    "terminal_answer_completed"
                    if self._close_request_id is not None and (owned_terminal_stop or success)
                    else None
                ),
                completion_close_request_id=(
                    self._close_request_id
                    if (owned_terminal_stop or (success and self._close_request_id is not None))
                    else None
                ),
            )

        except AgentCancelledError:
            raise
        except AgentRateLimitError:
            raise
        except SubmissionRejectedError:
            raise
        except AgentExecutionError:
            raise
        except AgentNotAvailableError:
            raise
        except GateBlockedError:  # re-raise for executor retry path
            raise  # Let executor handle as revision, not a crash
        except Exception as exc:
            # Log agent death event (don't pause — let error propagate to _run_loop)
            if self._process and self._runner_monitor and self._run_id:
                try:
                    exit_code = self._process.returncode
                    await self._runner_monitor.on_agent_died(
                        run_id=self._run_id,
                        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
                        exit_code=exit_code,
                        reason="agent_execution_error",
                        pause_run=False,
                        task_id=context.task_id,
                    )
                except Exception as e:
                    logger.warning(f"Failed to notify monitor of agent execution error: {e}")
            raise AgentExecutionError("cli_subprocess", str(exc)) from exc
        finally:
            # Ensure the subprocess is terminated so it doesn't become an orphan
            # when the asyncio task is cancelled (e.g. server shutdown/reload).
            if self._process is not None and self._process.returncode is None:
                try:
                    self._process.terminate()
                except Exception:
                    pass
            stop_task = self._terminal_answer_stop_task
            if stop_task is not None:
                typed_stop_task = cast(asyncio.Task[None], stop_task)
                if not typed_stop_task.done():
                    typed_stop_task.cancel()
                try:
                    await typed_stop_task
                except asyncio.CancelledError:
                    pass
                self._terminal_answer_stop_task = None
            self._process = None
            self._on_agent_metadata = None

    async def _report_process_metadata(self, process: asyncio.subprocess.Process) -> None:
        """Tell the caller which PID is doing this execution's work now."""
        if self._on_agent_metadata is None or not process.pid:
            return
        try:
            await self._on_agent_metadata({"pid": process.pid})
        except Exception as e:
            logger.warning(f"Failed to call on_agent_metadata callback: {e}")

    async def _run_commit_fix_pass(
        self,
        cmd: list[str],
        child_env: dict[str, str],
        working_dir: str,
        fix_prompt: str,
        on_output: LogLineCallback | None,
    ) -> list[str]:
        """Re-spawn the agent to fix pre-commit gate failures (bounded, best-effort).

        Mirrors the main read loop but is intentionally simpler: it drains stdout
        with the same per-read poll timeout and stuck-detection so it cannot hang,
        and feeds lines through ``self._parser`` so token usage accumulates across
        passes. Returns the readable lines produced by the fix pass.
        """
        proc = await self._subprocess_factory(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=working_dir,
            env=child_env,
            limit=8 * 1024 * 1024,
        )
        self._process = proc
        await self._report_process_metadata(proc)

        if proc.stdin is not None:
            try:
                proc.stdin.write(fix_prompt.encode())
                proc.stdin.write(b"\n")
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, ConnectionError, RuntimeError):
                pass
            if self._stdin_mode == "close":
                proc.stdin.close()

        nudger = Nudger(self._nudger_config, self._time_provider)
        lines: list[str] = []
        raw_buf: bytes = b""
        while True:
            if self._cancelled:
                proc.terminate()
                raise AgentCancelledError("cli_subprocess")
            if proc.stdout is None:
                break
            try:
                chunk: bytes = await asyncio.wait_for(
                    proc.stdout.read(64 * 1024), timeout=self._poll_interval
                )
            except TimeoutError:
                if nudger.check() == NudgeAction.KILL:
                    proc.terminate()
                    break
                continue
            if not chunk:
                if raw_buf:
                    line = raw_buf.decode(errors="replace").rstrip()
                    if line:
                        lines.append(line)
                        if self._parser is not None:
                            self._parser.parse_line(line)
                break
            raw_buf += chunk
            nudger.record_output()
            while b"\n" in raw_buf:
                line_bytes, raw_buf = raw_buf.split(b"\n", 1)
                line = line_bytes.decode(errors="replace").rstrip()
                lines.append(line)
                if self._parser is not None:
                    self._parser.parse_line(line)

        if on_output and lines:
            await on_output(lines)
        await proc.wait()
        return lines

    async def _submit_with_bounded_correction(
        self,
        *,
        on_submit: SubmitCallback,
        cmd: list[str],
        child_env: dict[str, str],
        working_dir: str,
        on_output: LogLineCallback | None,
    ) -> list[str]:
        """Retry actionable post-exit submission rejection with a fresh CLI turn."""
        fix_lines: list[str] = []
        attempts = 0
        empty_submit = cast(Callable[[], Awaitable[SubmitCallbackResult]], on_submit)
        while True:
            try:
                acknowledgement = await empty_submit()
                if acknowledgement is not None and acknowledgement.disposition == "rejected":
                    raise SubmissionRejectedError(acknowledgement)
                return fix_lines
            except WorktreeCommitError as exc:
                rejection = exc
            except SubmissionRejectedError as exc:
                rejection = exc
                if submission_rejection_requires_stop(exc.acknowledgement):
                    raise
            if attempts >= self._max_commit_fix_attempts:
                raise rejection
            attempts += 1
            logger.warning(
                "cli_subprocess: submit rejected by validation; "
                "re-prompting agent to fix (attempt %d/%d)",
                attempts,
                self._max_commit_fix_attempts,
            )
            fix_prompt = (
                "Your previous submission was rejected by the project's authoritative "
                "validation checks. Do NOT run `git commit` — the orchestrator commits "
                "on submit. Fix ALL of the issues below in the existing files, then stop:\n\n"
                + str(rejection)
            )
            fix_lines.extend(
                await self._run_commit_fix_pass(cmd, child_env, working_dir, fix_prompt, on_output)
            )

    async def cancel(self) -> None:
        """Cancel execution."""
        self._cancelled = True
        if self._process is not None:
            self._process.terminate()

    async def request_terminal_answer_completion(self) -> None:
        """Terminate the owned CLI process after its decision was durably staged."""
        self._terminal_answer_requested = True
        if self._process is not None and self._process.returncode is None:
            self._terminal_answer_stop_owned = True
            self._process.terminate()
            self._terminal_answer_stop_task = asyncio.create_task(
                self._watch_terminal_answer_stop(self._process)
            )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        """Stop or observe completion of the exact owned CLI process."""
        if request.execution_id != self._active_execution_id:
            raise ValueError("close request does not match the active CLI execution")
        if self._close_request_id is not None:
            if self._close_request_id != request.close_request_id:
                raise ValueError("active CLI execution already has a different close request")
            if self._close_delivery is None:
                raise ValueError("CLI close request is in progress without delivery evidence")
            return self._close_delivery
        process = self._process
        if process is None:
            raise ValueError("CLI does not own a process for staged closure")
        if process.returncode == 0:
            disposition = "already_completed"
        elif process.returncode is not None:
            raise ValueError("CLI process failed before close delivery")
        else:
            self._terminal_answer_requested = True
            self._terminal_answer_stop_owned = True
            process.terminate()
            self._terminal_answer_stop_task = asyncio.create_task(
                self._watch_terminal_answer_stop(process)
            )
            disposition = "stop_sent"
        self._close_request_id = request.close_request_id
        self._close_delivery = RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"process:{process.pid}",
            disposition=disposition,
        )
        return self._close_delivery

    async def request_submission_rejection_stop(self) -> None:
        """Stop the exact CLI process after a non-correctable MCP rejection.

        Unlike terminal-answer completion, this stop never becomes a success
        witness.  The graph executor observes the durable rejection and owns
        deterministic recovery.
        """
        if self._process is not None and self._process.returncode is None:
            self._process.terminate()


class ClaudeCliQuotaAgent:
    """Quota fetcher for the Claude CLI, authenticated via macOS keychain.

    Reads the OAuth access token stored by ``claude auth login`` in the
    macOS keychain (service name ``"Claude Code-credentials"``), then calls
    the internal Anthropic usage API to get per-bucket utilisation figures.

    The ``name`` must match the ``AgentOption.name`` emitted by
    ``ToolDetector._detect_cli_tools()`` for the ``claude`` binary.
    """

    name = "claude"

    def get_quota(self, fetcher: Any = None) -> AgentQuota | None:
        """Fetch quota from the Anthropic OAuth usage API.

        Returns ``None`` if the CLI is not installed, the keychain entry is
        missing (e.g. non-macOS platforms or not logged in), or the API call
        fails.
        """
        import json as _json
        import subprocess as _sp
        import sys as _sys

        if shutil.which("claude") is None:
            return None

        # Keychain access is macOS-only
        if _sys.platform != "darwin" or shutil.which("security") is None:
            return None

        # Retrieve the OAuth access token from the macOS keychain
        try:
            result = _sp.run(
                [
                    "security",
                    "find-generic-password",
                    "-s",
                    "Claude Code-credentials",
                    "-g",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode != 0:
                return None

            # Password appears in stderr as: password: "...json..."
            combined = result.stdout + result.stderr
            password_line = next(
                (line for line in combined.splitlines() if line.startswith("password:")),
                None,
            )
            if not password_line:
                return None

            # Strip leading 'password: "' and trailing '"'
            raw_json = password_line[len('password: "') : -1]
            creds = _json.loads(raw_json)
            token: str | None = creds.get("claudeAiOauth", {}).get("accessToken")
            if not token:
                return None
        except Exception:
            return None

        # Call the internal Anthropic OAuth usage API.
        # The User-Agent header is required — without it the API returns 429.
        try:
            import httpx as _httpx

            resp = _httpx.get(
                "https://api.anthropic.com/api/oauth/usage",
                headers={
                    "Authorization": f"Bearer {token}",
                    "anthropic-beta": "oauth-2025-04-20",
                    "User-Agent": "claude-code/2.1.71",
                },
                timeout=5.0,
            )
            resp.raise_for_status()
            data: dict[str, Any] = resp.json()
        except Exception:
            return None

        # --- Parse the response ---
        five_hour: dict[str, Any] = data.get("five_hour") or {}
        seven_day: dict[str, Any] = data.get("seven_day") or {}
        seven_day_sonnet: dict[str, Any] = data.get("seven_day_sonnet") or {}
        extra: dict[str, Any] = data.get("extra_usage") or {}

        week_used_pct = float(seven_day.get("utilization", 0))
        week_remaining_pct = 100.0 - week_used_pct
        session_used_pct = float(five_hour.get("utilization", 0))
        session_remaining_pct = 100.0 - session_used_pct

        # Determine resets date for the weekly bucket (for label only)
        week_resets_at: str | None = seven_day.get("resets_at")
        resets_label = ""
        if week_resets_at:
            try:
                dt = datetime.fromisoformat(week_resets_at.replace("Z", "+00:00"))
                resets_label = f"resets {dt.strftime('%b %d')}"
            except Exception:
                pass

        # Build compact label
        label_parts = [f"Claude Max — 7d: {week_remaining_pct:.0f}%"]
        label_parts.append(f"session: {session_remaining_pct:.0f}%")
        if seven_day_sonnet:
            sonnet_used_pct = float(seven_day_sonnet.get("utilization", 0))
            label_parts.append(f"sonnet: {100.0 - sonnet_used_pct:.0f}%")
        if resets_label:
            label_parts.append(resets_label)

        # Build structured breakdown for expanded sidebar view
        buckets: list[QuotaBucket] = [
            QuotaBucket(
                label="7-day weekly",
                remaining_pct=week_remaining_pct,
                resets_at=seven_day.get("resets_at"),
            ),
            QuotaBucket(
                label="5-hour session",
                remaining_pct=session_remaining_pct,
                resets_at=five_hour.get("resets_at"),
            ),
        ]
        if seven_day_sonnet:
            sonnet_used_pct = float(seven_day_sonnet.get("utilization", 0))
            buckets.append(
                QuotaBucket(
                    label="Sonnet weekly",
                    remaining_pct=100.0 - sonnet_used_pct,
                    resets_at=seven_day_sonnet.get("resets_at"),
                )
            )
        if extra.get("is_enabled"):
            extra_limit = float(extra.get("monthly_limit", 0)) / 100  # cents → USD
            extra_used = float(extra.get("used_credits", 0)) / 100
            extra_remaining = round(extra_limit - extra_used, 2)
            buckets.append(
                QuotaBucket(
                    label="Extra usage",
                    remaining_usd=extra_remaining,
                )
            )

        return AgentQuota(
            balance_pct=week_remaining_pct,
            label=" · ".join(label_parts),
            breakdown=buckets,
        )
