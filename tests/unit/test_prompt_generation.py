"""Runner-specific prompt contracts used by graph execution."""

from typing import Literal

from orchestrator.runners import CLIAgent, build_codex_server_prompt, build_openhands_prompt
from orchestrator.runners.types import ExecutionContext


def _shared_system_prompt() -> str:
    """Representative task text passed to active runner prompt builders."""
    return "Task prompt"


def _shared_verifier_system_prompt() -> str:
    return "Verifier prompt"


def _make_context(
    prompt: str,
    work_mode: Literal["implementation", "oversight"] = "implementation",
) -> ExecutionContext:
    return ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp",
        prompt=prompt,
        requirements=["R1: do the thing"],
        work_mode=work_mode,
    )


def _make_context_with_api(prompt: str) -> ExecutionContext:
    return ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp",
        prompt=prompt,
        requirements=["R1: do the thing"],
        api_base_url="http://localhost:8000",
    )


def test_manual_git_commit_prohibition_in_cli_agent_prompt() -> None:
    """CLIAgent.build_prompt explicitly adds no-manual-commit instructions."""
    shared_prompt = _shared_system_prompt()
    context = _make_context(shared_prompt)
    # Without api_base_url, build_prompt adds git workflow section for builder phase
    result = CLIAgent.build_prompt(shared_prompt, context)
    assert "Do not run `git commit` manually" in result
    assert "auto-commits uncommitted changes" in result


def test_manual_git_commit_prohibition_in_codex_server_prompt() -> None:
    """build_codex_server_prompt explicitly adds no-manual-commit instructions."""
    shared_prompt = _shared_system_prompt()
    context = _make_context(shared_prompt)
    result = build_codex_server_prompt(context, is_verifier=False)
    assert "Do not run `git commit` manually" in result
    assert "auto-commits uncommitted changes" in result


def test_manual_git_commit_prohibition_in_openhands_prompt() -> None:
    """build_openhands_prompt explicitly adds no-manual-commit instructions."""
    shared_prompt = _shared_system_prompt()
    context = _make_context(shared_prompt)
    result = build_openhands_prompt(context, is_verifier=False)
    assert "Do not run `git commit` manually" in result
    assert "auto-commits uncommitted changes" in result


def test_runner_prompt_allows_submission_while_host_validation_is_pending() -> None:
    context = _make_context(_shared_system_prompt())
    context.host_validation_command = "make test-host"
    for build_prompt in (build_codex_server_prompt, build_openhands_prompt):
        prompt = build_prompt(context)
        assert "Checklist updates are advisory." in prompt
        assert "with host validation pending" in prompt
        assert "All CRITICAL requirements" not in prompt


def test_avoiding_loops_removed_from_openhands_builder_prompt() -> None:
    """'Avoiding Loops' section must not appear in the openhands builder prompt."""
    shared_prompt = _shared_system_prompt()
    context = _make_context(shared_prompt)
    result = build_openhands_prompt(context, is_verifier=False)
    assert "Avoiding Loops" not in result


def test_avoiding_loops_removed_from_openhands_verifier_prompt() -> None:
    """'Avoiding Loops' section must not appear in the openhands verifier prompt."""
    shared_prompt = _shared_system_prompt()
    context = _make_context(shared_prompt)
    result = build_openhands_prompt(context, is_verifier=True)
    assert "Avoiding Loops" not in result


def test_cli_agent_includes_git_workflow_section() -> None:
    """CLIAgent.build_prompt includes a dedicated Git Workflow section."""
    shared_prompt = _shared_system_prompt()
    context = _make_context(shared_prompt)
    result = CLIAgent.build_prompt(shared_prompt, context)
    assert "## Git Workflow" in result
    assert "git --no-pager" in result
    assert "Do not run `git commit` manually" in result


def test_cli_agent_oversight_prompt_limits_git_workflow() -> None:
    context = _make_context("Task prompt", work_mode="oversight")
    result = CLIAgent.build_prompt("Task prompt", context)

    assert "auto-commits allowed changes" in result
    assert "Do not edit source code, tests, dependency files" in result
    assert "commit your changes to git" not in result


def test_cli_agent_oversight_verifier_prompt_avoids_code_review() -> None:
    context = _make_context("Verifier prompt", work_mode="oversight")
    context.graph_mcp_url = "http://localhost:8000/mcp-graph/token/sse"
    result = CLIAgent.build_prompt(
        "Verifier prompt", context, callback_channel="mcp", phase="verifying"
    )

    assert "Reviewing Oversight Artifacts" in result
    assert "Review the oversight artifacts" in result
    assert "Reviewing Code" not in result
    assert "Review the code changes made by the builder" not in result


def test_cli_agent_no_git_section_for_verifier() -> None:
    """CLIAgent.build_prompt does NOT add git workflow for verifier phase."""
    shared_prompt = _shared_system_prompt()
    context = _make_context(shared_prompt)
    # api_base_url=None, verifying phase — returns prompt unchanged (no git section)
    result = CLIAgent.build_prompt(shared_prompt, context, phase="verifying")
    assert "## Git Workflow" not in result


def test_openhands_prompt_includes_file_rereading_avoidance() -> None:
    """build_openhands_prompt includes file re-reading avoidance instructions."""
    context = _make_context("Some prompt")
    result = build_openhands_prompt(context, is_verifier=False)
    assert "re-read" in result.lower() or "NEVER re-read" in result
    assert "File Exploration Guidelines" in result


def test_openhands_prompt_includes_docker_awareness() -> None:
    """build_openhands_prompt includes Docker/container awareness instructions."""
    context = _make_context("Some prompt")
    result = build_openhands_prompt(context, is_verifier=False)
    assert "Container Awareness" in result or "Docker" in result


def test_openhands_prompt_includes_git_workflow() -> None:
    """build_openhands_prompt includes a Git Workflow section."""
    context = _make_context("Some prompt")
    result = build_openhands_prompt(context, is_verifier=False)
    assert "## Git Workflow" in result


def test_openhands_prompt_oversight_mode_blocks_implementation_work() -> None:
    context = _make_context("Some prompt", work_mode="oversight")
    result = build_openhands_prompt(context, is_verifier=False)

    assert "Perform only oversight/documentation/API operations" in result
    assert "auto-commits allowed changes" in result
    assert "Implement each requirement." not in result
    assert "commit your changes to git" not in result


def test_openhands_verifier_prompt_oversight_mode_avoids_code_review() -> None:
    context = _make_context("Some prompt", work_mode="oversight")
    result = build_openhands_prompt(context, is_verifier=True)

    assert "Review the oversight artifacts" in result
    assert "Review the code changes made by the builder" not in result
    assert "Do not require source, test, dependency" in result


def test_codex_prompt_includes_sandbox_constraints() -> None:
    """build_codex_server_prompt includes sandbox constraint instructions."""
    context = _make_context("Some prompt")
    result = build_codex_server_prompt(context, is_verifier=False)
    assert "Sandbox Constraints" in result
    assert "network" in result.lower()


def test_codex_prompt_includes_response_style() -> None:
    """build_codex_server_prompt includes response style guidance."""
    context = _make_context("Some prompt")
    result = build_codex_server_prompt(context, is_verifier=False)
    assert "Response Style" in result
    assert "concise" in result.lower()


def test_codex_prompt_includes_git_workflow() -> None:
    """build_codex_server_prompt includes a Git Workflow section."""
    context = _make_context("Some prompt")
    result = build_codex_server_prompt(context, is_verifier=False)
    assert "## Git Workflow" in result


def test_codex_prompt_oversight_mode_blocks_implementation_work() -> None:
    context = _make_context("Some prompt", work_mode="oversight")
    result = build_codex_server_prompt(context, is_verifier=False)

    assert "Perform only oversight/documentation/API operations" in result
    assert "auto-commits allowed changes" in result
    assert "Implement each requirement." not in result
    assert "commit your changes to git" not in result


def test_codex_verifier_prompt_oversight_mode_avoids_code_review() -> None:
    context = _make_context("Some prompt", work_mode="oversight")
    result = build_codex_server_prompt(context, is_verifier=True)

    assert "Review the oversight artifacts" in result
    assert "Review the code changes made by the builder" not in result


def test_agent_specific_sections_not_in_verifier_prompts() -> None:
    """Agent-specific builder sections should not appear in verifier prompts."""
    context = _make_context("Some prompt")
    # Codex verifier prompt should not have sandbox constraints or response style
    codex_verifier = build_codex_server_prompt(context, is_verifier=True)
    assert "Sandbox Constraints" not in codex_verifier
    assert "Response Style" not in codex_verifier
    # OpenHands verifier should not have file re-reading avoidance
    oh_verifier = build_openhands_prompt(context, is_verifier=True)
    assert "File Exploration Guidelines" not in oh_verifier


def test_cli_verifier_prompt_includes_git_review_instructions() -> None:
    """Graph verifier prompts include git --no-pager review commands.

    The CLI agent has terminal access and uses git to inspect builder changes.
    The git review instructions were removed from the shared system prompt and
    must now live exclusively in the CLI verifier prompt builder.
    """
    shared_prompt = _shared_verifier_system_prompt()
    context = _make_context_with_api(shared_prompt)
    context.graph_mcp_url = "http://localhost:8000/mcp-graph/token/sse"
    context.api_base_url = None
    result = CLIAgent.build_prompt(shared_prompt, context, phase="verifying")
    assert "## Reviewing Code" in result
    assert "git --no-pager" in result
    assert "git --no-pager log --oneline" in result
    assert "git --no-pager diff HEAD~1" in result
    assert "git --no-pager show HEAD --stat" in result


def test_openhands_verifier_prompt_includes_git_review_instructions() -> None:
    """build_openhands_prompt (is_verifier=True) includes git --no-pager review commands.

    OpenHands has terminal access and already includes git tips in its verifier
    prompt under 'Terminal Tips'.
    """
    context = _make_context("Some prompt")
    result = build_openhands_prompt(context, is_verifier=True)
    assert "git --no-pager" in result
    assert "git --no-pager show HEAD" in result
