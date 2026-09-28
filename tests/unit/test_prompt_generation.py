"""Tests for prompt generation."""

from typing import Literal

from orchestrator.runners import build_codex_server_prompt
from orchestrator.runners import build_openhands_prompt
from orchestrator.runners import CLIAgent
from orchestrator.runners.types import ExecutionContext
from orchestrator.config.models import (
    AutoVerifyConfig,
    AutoVerifyItemConfig,
    RequirementConfig,
    RubricItemConfig,
    SubmissionTemplateConfig,
    TaskConfig,
    VerifierConfig,
)
from orchestrator.state.models import Attempt, TaskState
from orchestrator.workflow import (
    CompressedDecision,
    CompressedDecisions,
    generate_builder_prompt,
    generate_recovery_prompt,
    generate_verifier_prompt,
    get_task_context,
)


def _task_config(
    task_context: str = "Implement {{feature}}",
    model_overrides: dict[str, dict[str, str]] | None = None,
    rubric: list[RubricItemConfig] | None = None,
    work_mode: Literal["implementation", "oversight"] = "implementation",
    auto_verify: AutoVerifyConfig | None = None,
) -> TaskConfig:
    verifier = VerifierConfig()
    if rubric:
        verifier = VerifierConfig(rubric=rubric)
    return TaskConfig(
        id="T-01",
        title="Test Task",
        task_context=task_context,
        model_overrides=model_overrides,
        requirements=[
            RequirementConfig(id="R1", desc="Create the feature"),
            RequirementConfig(id="R2", desc="Add tests"),
        ],
        verifier=verifier,
        work_mode=work_mode,
        auto_verify=auto_verify or AutoVerifyConfig(),
    )


def _task_state(verifier_comment: str | None = None) -> TaskState:
    state = TaskState(id="task-1", config_id="T-01")
    if verifier_comment:
        state.attempts.append(Attempt(attempt_num=1, verifier_comment=verifier_comment))
    return state


# --- get_task_context ---


def test_get_task_context_default() -> None:
    config = _task_config(task_context="Default context")
    assert get_task_context(config) == "Default context"


def test_get_task_context_no_model() -> None:
    config = _task_config(
        task_context="Default context",
        model_overrides={"claude": {"task_context": "Claude context"}},
    )
    assert get_task_context(config, model=None) == "Default context"


def test_get_task_context_model_override_applied() -> None:
    config = _task_config(
        task_context="Default context",
        model_overrides={"claude": {"task_context": "Claude context"}},
    )
    assert get_task_context(config, model="claude") == "Claude context"


def test_get_task_context_model_not_in_overrides() -> None:
    config = _task_config(
        task_context="Default context",
        model_overrides={"claude": {"task_context": "Claude context"}},
    )
    assert get_task_context(config, model="gpt4") == "Default context"


# --- generate_builder_prompt ---


def test_builder_prompt_basic() -> None:
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(config, state, {"feature": "auth"})

    assert "auth" in prompt.task_context  # Variable substituted
    assert "{{feature}}" not in prompt.task_context
    assert len(prompt.requirements) == 2
    assert "Create the feature" in prompt.requirements[0]
    assert "software developer" in prompt.system.lower()
    assert "builder phase" in prompt.system.lower()
    assert prompt.previous_feedback is None


def test_builder_prompt_variable_substitution() -> None:
    config = _task_config(task_context="Build {{name}} for {{team}}")
    state = _task_state()
    prompt = generate_builder_prompt(config, state, {"name": "widget", "team": "platform"})

    assert "widget" in prompt.task_context
    assert "platform" in prompt.task_context
    assert "{{name}}" not in prompt.task_context


def test_builder_prompt_variable_substitution_is_one_pass_for_task_and_step_context() -> None:
    config = _task_config(task_context="Build {{feature}}; keep {{missing}}")
    state = _task_state()
    variables = {"feature": "{{request}}", "request": "actual request"}

    prompt = generate_builder_prompt(
        config,
        state,
        variables,
        step_context="Prepare {{feature}}; keep {{missing}}",
    )

    assert prompt.task_context == "Build {{request}}; keep {{missing}}"
    assert prompt.step_context == "Prepare {{request}}; keep {{missing}}"


def test_recovery_prompt_variable_substitution_is_one_pass() -> None:
    config = _task_config(task_context="Recover {{feature}}; keep {{missing}}")
    state = _task_state()

    prompt = generate_recovery_prompt(
        config,
        state,
        failure_context="failed",
        run_config={"feature": "{{request}}", "request": "actual request"},
    )

    assert prompt.task_description == "Recover {{request}}; keep {{missing}}"
    assert "Recover {{request}}; keep {{missing}}" in prompt.user


def test_builder_prompt_model_override() -> None:
    config = _task_config(
        task_context="Default context",
        model_overrides={"claude": {"task_context": "Claude-specific for {{feature}}"}},
    )
    state = _task_state()
    prompt = generate_builder_prompt(config, state, {"feature": "auth"}, model="claude")

    assert "Claude-specific for auth" in prompt.task_context


def test_builder_prompt_previous_feedback() -> None:
    config = _task_config()
    state = _task_state(verifier_comment="Fix the error handling")
    prompt = generate_builder_prompt(config, state, {"feature": "auth"})

    assert prompt.previous_feedback == "Fix the error handling"
    assert "Previous Feedback" in prompt.user
    assert "Fix the error handling" in prompt.user


def test_builder_prompt_no_feedback_on_first_attempt() -> None:
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(config, state, {"feature": "auth"})

    assert prompt.previous_feedback is None
    assert "Previous Feedback" not in prompt.user


def test_builder_prompt_oversight_mode_blocks_implementation_work() -> None:
    config = _task_config(work_mode="oversight")
    state = _task_state()
    prompt = generate_builder_prompt(config, state, {"feature": "auth"})

    assert "oversight task" in prompt.system
    assert "Perform only oversight, documentation, or orchestrator API/MCP operations" in (
        prompt.system
    )
    assert "Do not edit source code, tests, dependency files, lockfiles" in prompt.system
    assert "Implement all requirements" not in prompt.system


# --- generate_verifier_prompt ---


def test_verifier_prompt_basic() -> None:
    config = _task_config()
    state = _task_state()
    prompt = generate_verifier_prompt(config, state)

    assert len(prompt.requirements) == 2
    assert "code reviewer" in prompt.system.lower()
    assert "verifier phase" in prompt.system.lower()
    assert "Grade each requirement" in prompt.submission_instructions


def test_verifier_prompt_oversight_mode_reviews_oversight_artifacts() -> None:
    config = _task_config(work_mode="oversight")
    state = _task_state()
    prompt = generate_verifier_prompt(config, state)

    assert "oversight reviewer" in prompt.system
    assert "Review the oversight artifacts" in prompt.system
    assert "Do not require or suggest source code, tests" in prompt.system
    assert "Review the code changes made by the builder" not in prompt.system
    assert "code reviewer" not in prompt.system


def test_verifier_prompt_with_rubric() -> None:
    config = _task_config(
        rubric=[
            RubricItemConfig(id="Q1", text="Is the code well-structured?"),
            RubricItemConfig(id="Q2", text="Are edge cases handled?"),
        ],
    )
    state = _task_state()
    prompt = generate_verifier_prompt(config, state)

    assert len(prompt.rubric) == 2
    assert "well-structured" in prompt.rubric[0]
    assert "Rubric Questions" in prompt.user


def test_verifier_prompt_rubric_auto_generated_from_requirements() -> None:
    """When no rubric is provided, one item per requirement is auto-generated."""
    config = _task_config()
    state = _task_state()
    prompt = generate_verifier_prompt(config, state)

    # Auto-generated: one rubric item per requirement (R1, R2).
    assert len(prompt.rubric) == 2
    assert "[R1]" in prompt.rubric[0]
    assert "[R2]" in prompt.rubric[1]
    # The rubric section is shown in the user prompt (not the fallback text).
    assert "Evaluate based on requirements only" not in prompt.user


def test_verifier_prompt_submission_instructions() -> None:
    config = TaskConfig(
        id="T-01",
        title="Test",
        task_context="Context",
        requirements=[RequirementConfig(id="R1", desc="Test")],
        verifier=VerifierConfig(
            submission_template=SubmissionTemplateConfig(
                grade_scale=["A", "B", "C"],
                require_reason_if_below="A",
                require_remediation_if_below="B",
            ),
        ),
    )
    state = _task_state()
    prompt = generate_verifier_prompt(config, state)

    assert "A, B, C" in prompt.submission_instructions
    assert "reason if grade below A" in prompt.submission_instructions
    assert "remediation if grade below B" in prompt.submission_instructions


def test_verifier_prompt_renders_resolved_contract_and_current_attempt_evidence() -> None:
    """Verifier context includes the current contract and only current receipts."""
    config = _task_config(task_context="Implement the {{feature}} parser")
    state = TaskState(id="task-1", config_id="T-01", current_attempt=2)
    state.attempts.extend(
        [
            Attempt(
                attempt_num=1,
                verifier_comment="old builder feedback must not be copied",
                end_commit="old-candidate",
                auto_verify_results=[
                    {
                        "item_id": "old-check",
                        "cmd": "old command",
                        "passed": True,
                        "exit_code": 0,
                        "output": "old receipt",
                    }
                ],
            ),
            Attempt(
                attempt_num=2,
                end_commit="current-candidate",
                auto_verify_results=[
                    {
                        "item_id": "unicode",
                        "cmd": "uv run pytest tests/test_unicode.py -q",
                        "passed": False,
                        "exit_code": 1,
                        "output": "current failure",
                    }
                ],
            ),
        ]
    )

    config = _task_config(
        task_context="Implement the auth parser",
        auto_verify=AutoVerifyConfig(
            items=[AutoVerifyItemConfig(id="unicode", cmd="uv run pytest tests/test_unicode.py -q")]
        ),
    )
    prompt = generate_verifier_prompt(
        config,
        state,
        step_context="This step implements the parser.",
    )

    assert "## Task Context\nImplement the auth parser" in prompt.user
    assert "This step implements the parser." in prompt.user
    assert "uv run pytest tests/test_unicode.py -q" in prompt.user
    assert "current-candidate" in prompt.user
    assert "current failure" in prompt.user
    assert "old-candidate" not in prompt.user
    assert "old receipt" not in prompt.user
    assert "old builder feedback" not in prompt.user


def test_verifier_prompt_resolves_step_context_variables() -> None:
    config = _task_config(task_context="Implement {{feature}}")
    prompt = generate_verifier_prompt(
        config,
        _task_state(),
        step_context="The {{feature}} step is in scope.",
        run_config={"feature": "auth"},
    )

    assert "The auth step is in scope." in prompt.user
    assert "{{feature}}" not in prompt.user


def test_verifier_prompt_does_not_promote_prior_receipt_without_current_evidence() -> None:
    """A correction with no receipt says the configured check is unproven."""
    config = _task_config(
        auto_verify=AutoVerifyConfig(
            items=[AutoVerifyItemConfig(id="current-check", cmd="uv run pytest -q")]
        )
    )
    state = TaskState(id="task-1", config_id="T-01", current_attempt=2)
    state.attempts.extend(
        [
            Attempt(
                attempt_num=1,
                end_commit="old-candidate",
                auto_verify_results=[
                    {
                        "item_id": "old-check",
                        "cmd": "old command",
                        "passed": True,
                        "exit_code": 0,
                        "output": "old receipt",
                    }
                ],
            ),
            Attempt(attempt_num=2, end_commit="current-candidate"),
        ]
    )

    prompt = generate_verifier_prompt(config, state)

    assert "old receipt" not in prompt.user
    assert "No trustworthy current-attempt receipts are available" in prompt.user
    assert "remain unproven evidence" in prompt.user
    assert "current-candidate" in prompt.user


def test_verifier_prompt_marks_mismatched_observation_unproven_and_bounds_fields() -> None:
    """Receipt-like state cannot claim proof when its command identity differs."""
    config = _task_config(
        auto_verify=AutoVerifyConfig(
            items=[AutoVerifyItemConfig(id="check", cmd="uv run pytest -q")]
        )
    )
    state = TaskState(id="task-1", config_id="T-01", current_attempt=1)
    state.attempts.append(
        Attempt(
            attempt_num=1,
            end_commit="observed-commit",
            auto_verify_results=[
                {
                    "item_id": "renamed-check",
                    "cmd": "a" * 900,
                    "passed": "false",
                    "exit_code": 0,
                    "output": "output",
                    "crashed": "false",
                    "crash_error": "e" * 3000,
                }
            ],
        )
    )

    prompt = generate_verifier_prompt(config, state)

    assert "unproven observation" in prompt.user
    assert "PASSED" not in prompt.user
    assert "uv run pytest -q" in prompt.user
    assert "a" * 513 not in prompt.user
    assert "e" * 2049 not in prompt.user


def test_verifier_prompt_resolves_task_and_acceptance_contract_from_run_config() -> None:
    config = _task_config(
        task_context="Implement {{feature}}",
        auto_verify=AutoVerifyConfig(
            items=[AutoVerifyItemConfig(id="check", cmd="uv run pytest {{suite}} -q")]
        ),
    )
    state = _task_state()

    prompt = generate_verifier_prompt(
        config, state, run_config={"feature": "auth", "suite": "tests/auth"}
    )

    assert prompt.task_context == "Implement auth"
    assert "Implement auth" in prompt.user
    assert "[check; must=True] uv run pytest tests/auth -q" in prompt.user
    assert "{{feature}}" not in prompt.user
    assert "{{suite}}" not in prompt.user


# --- step_context in builder prompt ---


def test_builder_prompt_without_step_context_unchanged() -> None:
    """Prompt without step_context should not include Step Context section."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(config, state, {"feature": "auth"})

    assert prompt.step_context is None
    assert "## Step Context" not in prompt.user
    # Prompt should start with ## Task
    assert prompt.user.startswith("## Task\n")


def test_builder_prompt_with_step_context() -> None:
    """Prompt with step_context should include Step Context section before task."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(
        config, state, {"feature": "auth"}, step_context="This step sets up the backend."
    )

    assert prompt.step_context == "This step sets up the backend."
    assert "## Step Context\nThis step sets up the backend." in prompt.user
    # Step Context should appear before Task
    step_ctx_pos = prompt.user.index("## Step Context")
    task_pos = prompt.user.index("## Task")
    assert step_ctx_pos < task_pos


def test_builder_prompt_step_context_variable_substitution() -> None:
    """Variable substitution should work in step_context the same as task_context."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth", "team": "platform"},
        step_context="Setting up {{feature}} for {{team}}.",
    )

    assert prompt.step_context == "Setting up auth for platform."
    assert "{{feature}}" not in prompt.step_context
    assert "{{team}}" not in prompt.step_context
    assert "Setting up auth for platform." in prompt.user


def test_builder_prompt_step_context_with_previous_feedback() -> None:
    """Step context and previous feedback should both appear in the prompt."""
    config = _task_config()
    state = _task_state(verifier_comment="Fix error handling")
    prompt = generate_builder_prompt(
        config, state, {"feature": "auth"}, step_context="Backend setup step."
    )

    assert "## Step Context" in prompt.user
    assert "## Previous Feedback" in prompt.user
    # Order: Step Context, Task, Requirements, Previous Feedback
    step_ctx_pos = prompt.user.index("## Step Context")
    task_pos = prompt.user.index("## Task")
    feedback_pos = prompt.user.index("## Previous Feedback")
    assert step_ctx_pos < task_pos < feedback_pos


# --- step_context in verifier prompt ---


def test_verifier_prompt_without_step_context_unchanged() -> None:
    """Verifier prompt without step_context should not include Step Context section."""
    config = _task_config()
    state = _task_state()
    prompt = generate_verifier_prompt(config, state)

    assert prompt.step_context is None
    assert "## Step Context" not in prompt.user
    # Prompt should start with ## Requirements to Verify
    assert prompt.user.startswith("## Requirements to Verify")


def test_verifier_prompt_with_step_context() -> None:
    """Verifier prompt with step_context should include Step Context section."""
    config = _task_config()
    state = _task_state()
    prompt = generate_verifier_prompt(config, state, step_context="This step sets up the backend.")

    assert prompt.step_context == "This step sets up the backend."
    assert "## Step Context\nThis step sets up the backend." in prompt.user
    # Step Context should appear before Requirements to Verify
    step_ctx_pos = prompt.user.index("## Step Context")
    req_pos = prompt.user.index("## Requirements to Verify")
    assert step_ctx_pos < req_pos


def test_verifier_prompt_step_context_is_not_substituted() -> None:
    """Verifier prompt does not do variable substitution on step_context.

    Variable substitution is a builder-only feature (builder has config dict,
    verifier does not). The step_context is passed through as-is.
    """
    config = _task_config()
    state = _task_state()
    prompt = generate_verifier_prompt(
        config, state, step_context="Review the {{feature}} implementation."
    )

    # Verifier does not do variable substitution, so {{feature}} remains as-is
    assert prompt.step_context == "Review the {{feature}} implementation."
    assert "Review the {{feature}} implementation." in prompt.user


# --- clarifications_path in builder prompt ---


def test_builder_prompt_without_clarifications_path_unchanged() -> None:
    """Prompt without clarifications_path should not include Clarifications section."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(config, state, {"feature": "auth"})

    assert prompt.clarifications_path is None
    assert "## Clarifications" not in prompt.user


def test_builder_prompt_with_clarifications_path() -> None:
    """Prompt with clarifications_path should include Clarifications section."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(
        config, state, {"feature": "auth"}, clarifications_path="/tmp/clarifications.md"
    )

    assert prompt.clarifications_path == "/tmp/clarifications.md"
    assert "## Clarifications" in prompt.user
    assert "/tmp/clarifications.md" in prompt.user
    assert "Previous clarifications from the human are recorded in:" in prompt.user
    assert "Review this file for context on decisions made." in prompt.user
    assert "use the request_clarification tool" in prompt.user


def test_builder_prompt_clarifications_path_positioned_after_step_context() -> None:
    """Clarifications section should appear after Step Context but before Task."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
        step_context="Backend setup step.",
        clarifications_path="/tmp/clarifications.md",
    )

    step_ctx_pos = prompt.user.index("## Step Context")
    clarifications_pos = prompt.user.index("## Clarifications")
    task_pos = prompt.user.index("## Task")
    assert step_ctx_pos < clarifications_pos < task_pos


def test_builder_prompt_clarifications_path_without_step_context() -> None:
    """Clarifications section should appear before Task when no Step Context."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(
        config, state, {"feature": "auth"}, clarifications_path="/tmp/clarifications.md"
    )

    clarifications_pos = prompt.user.index("## Clarifications")
    task_pos = prompt.user.index("## Task")
    assert clarifications_pos < task_pos
    # Should start with Step Context or Clarifications
    assert (
        prompt.user.startswith("## Clarifications") or prompt.user.startswith("## Step Context")
    ) or "## Step Context" not in prompt.user


def test_builder_prompt_clarifications_with_all_sections() -> None:
    """All sections should appear in correct order: Step Context, Clarifications, Task, Requirements, Previous Feedback."""
    config = _task_config()
    state = _task_state(verifier_comment="Fix error handling")
    prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
        step_context="Backend setup.",
        clarifications_path="/tmp/clarifications.md",
    )

    step_ctx_pos = prompt.user.index("## Step Context")
    clarifications_pos = prompt.user.index("## Clarifications")
    task_pos = prompt.user.index("## Task")
    req_pos = prompt.user.index("## Requirements")
    feedback_pos = prompt.user.index("## Previous Feedback")

    assert step_ctx_pos < clarifications_pos < task_pos < req_pos < feedback_pos


# --- clarifications_path in verifier prompt ---


def test_verifier_prompt_without_clarifications_path_unchanged() -> None:
    """Prompt without clarifications_path should not include Clarifications section."""
    config = _task_config()
    state = _task_state()
    prompt = generate_verifier_prompt(config, state)

    assert prompt.clarifications_path is None
    assert "## Clarifications" not in prompt.user


def test_verifier_prompt_with_clarifications_path() -> None:
    """Prompt with clarifications_path should include Clarifications section."""
    config = _task_config()
    state = _task_state()
    prompt = generate_verifier_prompt(config, state, clarifications_path="/tmp/clarifications.md")

    assert prompt.clarifications_path == "/tmp/clarifications.md"
    assert "## Clarifications" in prompt.user
    assert "/tmp/clarifications.md" in prompt.user
    assert "Previous clarifications from the human are recorded in:" in prompt.user
    assert "Review this file for context on decisions made." in prompt.user
    assert "use the request_clarification tool" in prompt.user


def test_verifier_prompt_clarifications_path_positioned_after_step_context() -> None:
    """Clarifications section should appear after Step Context but before Requirements."""
    config = _task_config()
    state = _task_state()
    prompt = generate_verifier_prompt(
        config,
        state,
        step_context="Backend review step.",
        clarifications_path="/tmp/clarifications.md",
    )

    step_ctx_pos = prompt.user.index("## Step Context")
    clarifications_pos = prompt.user.index("## Clarifications")
    req_pos = prompt.user.index("## Requirements to Verify")
    assert step_ctx_pos < clarifications_pos < req_pos


def test_verifier_prompt_clarifications_path_without_step_context() -> None:
    """Clarifications section should appear before Requirements when no Step Context."""
    config = _task_config()
    state = _task_state()
    prompt = generate_verifier_prompt(config, state, clarifications_path="/tmp/clarifications.md")

    clarifications_pos = prompt.user.index("## Clarifications")
    req_pos = prompt.user.index("## Requirements to Verify")
    assert clarifications_pos < req_pos


# --- clarification_line_range in builder prompt ---


def test_builder_prompt_with_clarification_line_range() -> None:
    """Prompt with clarification_line_range should include file path and line range."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
        clarifications_path="/artifact.md",
        clarification_line_range=("/artifact.md", 5, 12),
    )

    assert "lines 5\u201312" in prompt.user
    assert "/artifact.md" in prompt.user
    assert prompt.clarification_line_range == ("/artifact.md", 5, 12)


def test_builder_prompt_line_range_requires_clarifications_path() -> None:
    """clarification_line_range without clarifications_path does not add line-range text."""
    config = _task_config()
    state = _task_state()
    # Without clarifications_path, the clarification block is not emitted at all
    prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
        clarification_line_range=("/artifact.md", 5, 12),
    )

    assert "lines 5\u201312" not in prompt.user
    assert "## Clarifications" not in prompt.user


def test_builder_prompt_line_range_no_regression() -> None:
    """Without new params, output matches baseline (no regression)."""
    config = _task_config()
    state = _task_state()
    baseline_prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
    )
    explicit_none_prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
        clarification_line_range=None,
        skipped_questions=None,
        skip_reason=None,
    )

    assert explicit_none_prompt == baseline_prompt


# --- skipped_questions / skip_reason in builder prompt ---


def test_builder_prompt_with_skipped_questions() -> None:
    """Prompt with skipped_questions should include declined-to-answer message with reason."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
        clarifications_path="/artifact.md",
        skipped_questions=["Question 1"],
        skip_reason="Too vague",
    )

    assert "declined to answer" in prompt.user
    assert "Too vague" in prompt.user
    assert prompt.skipped_questions == ["Question 1"]


def test_builder_prompt_skip_without_reason() -> None:
    """skipped_questions without skip_reason uses 'none given' fallback."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
        clarifications_path="/artifact.md",
        skipped_questions=["Q1", "Q2"],
    )

    assert "declined to answer" in prompt.user
    assert "none given" in prompt.user
    assert '"Q1"' in prompt.user
    assert '"Q2"' in prompt.user


def test_builder_prompt_skip_requires_clarifications_path() -> None:
    """skipped_questions without clarifications_path does not add skip text."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
        skipped_questions=["Question 1"],
        skip_reason="Too vague",
    )

    assert "declined to answer" not in prompt.user
    assert "## Clarifications" not in prompt.user


def test_builder_prompt_line_range_and_skip_combined() -> None:
    """Both clarification_line_range and skipped_questions appear together."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
        clarifications_path="/artifact.md",
        clarification_line_range=("/artifact.md", 5, 12),
        skipped_questions=["Question 1"],
        skip_reason="Too vague",
    )

    assert "lines 5\u201312" in prompt.user
    assert "/artifact.md" in prompt.user
    assert "declined to answer" in prompt.user
    assert "Too vague" in prompt.user


# --- D4 dead-weight removal ---


def _shared_system_prompt() -> str:
    """Return the system section of a generated builder prompt."""
    config = _task_config()
    state = _task_state()
    return generate_builder_prompt(config, state, {"feature": "auth"}).system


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


def test_avoiding_loops_removed_from_shared_prompt() -> None:
    """'Avoiding Loops' section must not appear in the shared builder system prompt."""
    system = _shared_system_prompt()
    assert "Avoiding Loops" not in system


def test_required_sections_still_in_shared_prompt() -> None:
    """Required task context, requirements, and workflow sections remain in shared prompt."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(config, state, {"feature": "auth"})
    # Task context and requirements are in the user section
    assert "## Task" in prompt.user
    assert "## Requirements" in prompt.user
    # Workflow and callback instructions remain
    assert "BUILDER phase" in prompt.system
    assert "submit" in prompt.system.lower()


def test_manual_git_commit_prohibition_in_shared_prompt() -> None:
    """The shared builder prompt tells agents to let submission commit changes."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(config, state, {"feature": "auth"})
    assert "git add" not in prompt.system
    assert "Do not run `git commit` manually" in prompt.system
    assert "auto-commits on submit" in prompt.system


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


# --- Agent-specific behavioral instructions ---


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


# --- decisions= parameter in builder prompt ---


def _make_decisions(items: list[tuple[str, str, str]]) -> CompressedDecisions:
    """Helper to build CompressedDecisions from (question, decision, rationale) tuples."""
    return CompressedDecisions(
        decisions=[CompressedDecision(question=q, decision=d, rationale=r) for q, d, r in items],
        source_request_id="req1",
    )


def test_builder_prompt_with_decisions_embeds_compact_format() -> None:
    """Prompt with decisions= embeds compact decisions section in user text."""
    config = _task_config()
    state = _task_state()
    decisions = _make_decisions([("Which framework?", "React", "Need to choose frontend stack")])
    prompt = generate_builder_prompt(config, state, {"feature": "auth"}, decisions=decisions)

    assert "## Decisions from Clarifications" in prompt.user
    assert "Which framework?" in prompt.user
    assert "React" in prompt.user
    assert "Need to choose frontend stack" in prompt.user


def test_builder_prompt_with_decisions_does_not_use_raw_qa_section() -> None:
    """When decisions= is provided, the raw '## Clarifications' section is NOT used."""
    config = _task_config()
    state = _task_state()
    decisions = _make_decisions([("Q?", "A", "Context")])
    prompt = generate_builder_prompt(config, state, {"feature": "auth"}, decisions=decisions)

    # The raw Q&A prompt block ("Review this file...") should not appear
    assert "Previous clarifications from the human are recorded in:" not in prompt.user
    assert "Review this file for context on decisions made." not in prompt.user


def test_builder_prompt_decisions_stored_on_result() -> None:
    """BuilderPrompt.decisions field stores the CompressedDecisions object."""
    config = _task_config()
    state = _task_state()
    decisions = _make_decisions([("Q?", "A", "Context")])
    prompt = generate_builder_prompt(config, state, {"feature": "auth"}, decisions=decisions)

    assert prompt.decisions is decisions


def test_builder_prompt_decisions_none_no_decisions_section() -> None:
    """When decisions=None, no decisions section appears in the prompt."""
    config = _task_config()
    state = _task_state()
    prompt = generate_builder_prompt(config, state, {"feature": "auth"})

    assert "## Decisions from Clarifications" not in prompt.user
    assert prompt.decisions is None


def test_builder_prompt_decisions_with_clarifications_path_shows_archive_ref() -> None:
    """When decisions= and clarifications_path= are both set, archive path is shown."""
    config = _task_config()
    state = _task_state()
    decisions = _make_decisions([("Q?", "A", "Context")])
    prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
        decisions=decisions,
        clarifications_path="/archive/clarifications.md",
    )

    assert "## Decisions from Clarifications" in prompt.user
    assert "/archive/clarifications.md" in prompt.user
    # Raw Q&A section should not be used (decisions take over)
    assert "Previous clarifications from the human are recorded in:" not in prompt.user


def test_builder_prompt_decisions_positioned_before_task() -> None:
    """Decisions section appears before ## Task section."""
    config = _task_config()
    state = _task_state()
    decisions = _make_decisions([("Q?", "A", "Context")])
    prompt = generate_builder_prompt(config, state, {"feature": "auth"}, decisions=decisions)

    decisions_pos = prompt.user.index("## Decisions from Clarifications")
    task_pos = prompt.user.index("## Task")
    assert decisions_pos < task_pos


def test_builder_prompt_decisions_multiple_entries() -> None:
    """Multiple decisions are all embedded in the prompt."""
    config = _task_config()
    state = _task_state()
    decisions = _make_decisions(
        [
            ("Framework?", "React", "Frontend choice"),
            ("DB?", "PostgreSQL", "Database choice"),
            ("Auth?", "JWT", "Auth method"),
        ]
    )
    prompt = generate_builder_prompt(config, state, {"feature": "auth"}, decisions=decisions)

    assert "React" in prompt.user
    assert "PostgreSQL" in prompt.user
    assert "JWT" in prompt.user
    assert "Frontend choice" in prompt.user
    assert "Database choice" in prompt.user
    assert "Auth method" in prompt.user


def test_builder_prompt_decisions_with_skipped_questions() -> None:
    """Skipped questions note appears when decisions= and skipped_questions= are both set."""
    config = _task_config()
    state = _task_state()
    decisions = _make_decisions([("Q?", "A", "Context")])
    prompt = generate_builder_prompt(
        config,
        state,
        {"feature": "auth"},
        decisions=decisions,
        skipped_questions=["Optional question?"],
        skip_reason="Not relevant",
    )

    assert "declined to answer" in prompt.user
    assert "Not relevant" in prompt.user


# --- A7: Trim shared verifier system prompt (remove git-specific content) ---


def _shared_verifier_system_prompt() -> str:
    """Return the system section of a generated verifier prompt."""
    config = _task_config()
    state = _task_state()
    return generate_verifier_prompt(config, state).system


def test_reviewing_code_section_removed_from_shared_verifier_prompt() -> None:
    """The 'Reviewing Code' git section must NOT appear in the shared verifier system prompt.

    Git review instructions are agent-specific (CLI/OpenHands have terminal
    access; Codex does not). The shared prompt should only contain
    universal workflow instructions.
    """
    system = _shared_verifier_system_prompt()
    assert "## Reviewing Code" not in system
    assert "git --no-pager" not in system


def test_shared_verifier_system_prompt_still_has_required_sections() -> None:
    """Required verifier sections (role, workflow, grading, important) remain in shared prompt."""
    system = _shared_verifier_system_prompt()
    assert "code reviewer" in system.lower()
    assert "VERIFIER phase" in system
    assert "Grading Guidelines" in system
    assert "## Important" in system
    # Workflow steps still present
    assert "grade" in system.lower()
    assert "complete the verification" in system.lower()


# --- A8: Git review instructions migrated to agent-specific runners ---


def _make_context_with_api(prompt: str) -> ExecutionContext:
    """Return an ExecutionContext with api_base_url set (needed to trigger _build_verifier_prompt)."""
    return ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp",
        prompt=prompt,
        requirements=["R1: do the thing"],
        api_base_url="http://localhost:8000",
    )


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


def test_shared_verifier_prompt_does_not_contain_git_no_pager() -> None:
    """The shared verifier system prompt must not contain any git --no-pager commands.

    These are agent-specific and belong only in runners that have terminal access.
    """
    system = _shared_verifier_system_prompt()
    assert "git --no-pager" not in system
