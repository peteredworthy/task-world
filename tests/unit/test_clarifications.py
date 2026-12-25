"""Unit tests for clarification models and pure functions."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from orchestrator.workflow import (
    ClarificationAnswer,
    ClarificationValidationError,
    ClarificationQuestion,
    ClarificationRequest,
    ClarificationResponse,
    CompressedDecision,
    CompressedDecisions,
    build_artifact_header,
    compress_clarifications,
    decisions_from_config,
    format_clarification_artifact,
    resolve_artifact_path,
    resolve_worktree_artifact_path,
    validate_clarification_answers,
)


def test_clarification_question_model():
    """Test ClarificationQuestion model validation."""
    q = ClarificationQuestion(
        id="q1",
        question="What color?",
        context="Need to choose a theme color",
        options=["Red", "Blue", "Green"],
    )
    assert q.id == "q1"
    assert q.question == "What color?"
    assert len(q.options) == 3


def test_clarification_answer_model():
    """Test ClarificationAnswer model with selected option."""
    now = datetime.now(timezone.utc)
    a = ClarificationAnswer(
        question_id="q1",
        selected_option="Blue",
        answered_by="alice",
        answered_at=now,
    )
    assert a.question_id == "q1"
    assert a.selected_option == "Blue"
    assert a.free_text is None


def test_clarification_answer_with_free_text():
    """Test ClarificationAnswer model with free text."""
    now = datetime.now(timezone.utc)
    a = ClarificationAnswer(
        question_id="q1",
        free_text="Custom answer here",
        answered_by="alice",
        answered_at=now,
    )
    assert a.free_text == "Custom answer here"
    assert a.selected_option is None


def test_clarification_request_model():
    """Test ClarificationRequest model."""
    now = datetime.now(timezone.utc)
    q1 = ClarificationQuestion(id="q1", question="Q1?", context="Context1", options=["A", "B"])
    q2 = ClarificationQuestion(id="q2", question="Q2?", context="Context2", options=["X", "Y", "Z"])

    req = ClarificationRequest(
        id="req1",
        run_id="run123",
        task_id="task456",
        attempt_num=1,
        questions=[q1, q2],
        created_at=now,
    )
    assert req.id == "req1"
    assert len(req.questions) == 2
    assert req.responded_at is None


def test_clarification_response_model():
    """Test ClarificationResponse model."""
    now = datetime.now(timezone.utc)
    a1 = ClarificationAnswer(
        question_id="q1",
        selected_option="A",
        answered_by="bob",
        answered_at=now,
    )
    resp = ClarificationResponse(
        request_id="req1",
        answers=[a1],
        responded_at=now,
    )
    assert resp.request_id == "req1"
    assert len(resp.answers) == 1


def test_format_clarification_artifact_with_selected_options():
    """Test formatting with selected options."""
    now = datetime.now(timezone.utc)

    q1 = ClarificationQuestion(
        id="q1",
        question="What framework?",
        context="Need to select a frontend framework",
        options=["React", "Vue", "Svelte"],
    )
    q2 = ClarificationQuestion(
        id="q2",
        question="What styling?",
        context="Choose CSS approach",
        options=["Tailwind", "CSS Modules", "Styled Components"],
    )

    req = ClarificationRequest(
        id="req1",
        run_id="run123",
        task_id="task456",
        attempt_num=1,
        questions=[q1, q2],
        created_at=now,
    )

    a1 = ClarificationAnswer(
        question_id="q1",
        selected_option="React",
        answered_by="alice",
        answered_at=now,
    )
    a2 = ClarificationAnswer(
        question_id="q2",
        selected_option="Tailwind",
        answered_by="alice",
        answered_at=now,
    )

    resp = ClarificationResponse(
        request_id="req1",
        answers=[a1, a2],
        responded_at=now,
    )

    result, start_line, line_count = format_clarification_artifact(req, resp, "step1", 1)

    # Check return type metadata
    assert start_line == 0
    assert line_count > 0

    # Check header
    assert "## Clarification 1 (Step step1, Attempt 1)" in result
    assert f"**Requested:** {now.isoformat()}" in result

    # Check questions
    assert "### Q1: What framework?" in result
    assert "**Context:** Need to select a frontend framework" in result
    assert "1. React" in result
    assert "2. Vue" in result
    assert "3. Svelte" in result

    assert "### Q2: What styling?" in result
    assert "**Context:** Choose CSS approach" in result
    assert "1. Tailwind" in result

    # Check answers
    assert "**Answer:** React" in result
    assert "**Answer:** Tailwind" in result
    assert "**Answered by:** alice" in result
    assert f"**Answered at:** {now.isoformat()}" in result


def test_format_clarification_artifact_with_free_text():
    """Test formatting with free text answer."""
    now = datetime.now(timezone.utc)

    q1 = ClarificationQuestion(
        id="q1",
        question="Describe the feature",
        context="Need detailed requirements",
        options=["Option A", "Option B", "Other"],
    )

    req = ClarificationRequest(
        id="req1",
        run_id="run123",
        task_id="task456",
        attempt_num=2,
        questions=[q1],
        created_at=now,
    )

    a1 = ClarificationAnswer(
        question_id="q1",
        free_text="Custom detailed answer about the feature",
        answered_by="bob",
        answered_at=now,
    )

    resp = ClarificationResponse(
        request_id="req1",
        answers=[a1],
        responded_at=now,
    )

    result, start_line, line_count = format_clarification_artifact(req, resp, "step2", 2)

    assert start_line == 0
    assert line_count > 0
    assert "## Clarification 2 (Step step2, Attempt 2)" in result
    assert "**Answer:** (custom) Custom detailed answer about the feature" in result
    assert "**Answered by:** bob" in result


def test_format_clarification_artifact_unanswered_question():
    """Test formatting when a question hasn't been answered."""
    now = datetime.now(timezone.utc)

    q1 = ClarificationQuestion(
        id="q1",
        question="Question 1",
        context="Context 1",
        options=["A", "B"],
    )
    q2 = ClarificationQuestion(
        id="q2",
        question="Question 2",
        context="Context 2",
        options=["X", "Y"],
    )

    req = ClarificationRequest(
        id="req1",
        run_id="run123",
        task_id="task456",
        attempt_num=1,
        questions=[q1, q2],
        created_at=now,
    )

    # Only answer q1
    a1 = ClarificationAnswer(
        question_id="q1",
        selected_option="A",
        answered_by="alice",
        answered_at=now,
    )

    resp = ClarificationResponse(
        request_id="req1",
        answers=[a1],
        responded_at=now,
    )

    result, start_line, line_count = format_clarification_artifact(req, resp, "step1", 1)

    assert start_line == 0
    assert line_count > 0

    # Q1 should have answer
    assert "### Q1: Question 1" in result
    assert "**Answer:** A" in result

    # Q2 should appear but without answer section
    assert "### Q2: Question 2" in result
    assert "**Context:** Context 2" in result
    # Check that the answer markers for Q2 aren't there
    lines = result.split("\n")
    q2_section_start = next(i for i, line in enumerate(lines) if "### Q2:" in line)
    q2_section = lines[q2_section_start : q2_section_start + 10]
    assert not any("**Answer:**" in line for line in q2_section)


def test_build_artifact_header():
    """Test artifact header generation."""
    header = build_artifact_header()
    assert "# Clarifications Log" in header
    assert "Auto-generated by Orchestrator" in header
    assert "Referenced in build/verify phases" in header


def test_resolve_artifact_path_simple():
    """Test simple path template resolution."""
    template = "docs/{{project}}/clarifications.md"
    config = {"project": "myapp"}
    result = resolve_artifact_path(template, config)
    assert result == "docs/myapp/clarifications.md"


def test_resolve_artifact_path_multiple_vars():
    """Test path template with multiple variables."""
    template = "{{base}}/{{project}}/{{step}}/notes.md"
    config = {
        "base": "artifacts",
        "project": "web-app",
        "step": "step1",
    }
    result = resolve_artifact_path(template, config)
    assert result == "artifacts/web-app/step1/notes.md"


def test_resolve_artifact_path_no_vars():
    """Test path template with no variables."""
    template = "docs/clarifications.md"
    config = {"project": "myapp"}
    result = resolve_artifact_path(template, config)
    assert result == "docs/clarifications.md"


def test_resolve_artifact_path_missing_var():
    """Test path template when config doesn't have a variable."""
    template = "docs/{{project}}/{{missing}}/file.md"
    config = {"project": "myapp"}
    result = resolve_artifact_path(template, config)
    # Missing vars remain as-is
    assert result == "docs/myapp/{{missing}}/file.md"


def test_resolve_artifact_path_with_int_values():
    """Test path template with integer values in config."""
    template = "artifacts/run-{{run_id}}/step-{{step_num}}.md"
    config = {"run_id": 123, "step_num": 5}
    result = resolve_artifact_path(template, config)
    assert result == "artifacts/run-123/step-5.md"


def test_resolve_artifact_path_does_not_recursively_expand_nested_values():
    template = "docs/{{feature}}/{{missing}}.md"
    config = {"feature": "{{request}}", "request": "actual"}

    result = resolve_artifact_path(template, config)

    assert result == "docs/{{request}}/{{missing}}.md"


def test_resolve_worktree_artifact_path_accepts_contained_target(tmp_path: Path):
    result = resolve_worktree_artifact_path(
        tmp_path,
        "docs/{{feature}}/clarifications.md",
        {"feature": "share-ui"},
    )

    assert result == tmp_path / "docs" / "share-ui" / "clarifications.md"


@pytest.mark.parametrize("template", ["../outside.md", "/tmp/outside.md"])
def test_resolve_worktree_artifact_path_rejects_lexical_escape(
    tmp_path: Path,
    template: str,
):
    with pytest.raises(ClarificationValidationError):
        resolve_worktree_artifact_path(tmp_path, template, {})


def test_resolve_worktree_artifact_path_rejects_symlink_escape(tmp_path: Path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (tmp_path / "linked").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ClarificationValidationError, match="escapes"):
        resolve_worktree_artifact_path(tmp_path, "linked/clarifications.md", {})


# --- ClarificationQuestion validator tests ---


def test_validator_free_text_with_options_raises():
    """question_type='free_text' with non-empty options raises ValidationError."""
    with pytest.raises(ValidationError, match="options.*must be empty"):
        ClarificationQuestion(
            id="q1",
            question="Describe it",
            context="Context",
            options=["A", "B"],
            question_type="free_text",
        )


def test_validator_single_select_empty_options_raises():
    """question_type='single_select' with empty options raises ValidationError."""
    with pytest.raises(ValidationError, match="options.*must be non-empty"):
        ClarificationQuestion(
            id="q1",
            question="Pick one",
            context="Context",
            options=[],
            question_type="single_select",
        )


def test_validator_number_min_greater_than_max_raises():
    """question_type='number' with min=5, max=2 raises ValidationError."""
    with pytest.raises(ValidationError, match="min.*<=.*max"):
        ClarificationQuestion(
            id="q1",
            question="Enter a number",
            context="Context",
            options=[],
            question_type="number",
            min=5,
            max=2,
        )


def test_validator_single_select_valid():
    """question_type='single_select' with non-empty options succeeds."""
    q = ClarificationQuestion(
        id="q1",
        question="Pick one",
        context="Context",
        options=["A", "B"],
        question_type="single_select",
    )
    assert q.question_type == "single_select"
    assert q.options == ["A", "B"]


def test_validator_multi_select_valid():
    """question_type='multi_select' with non-empty options succeeds."""
    q = ClarificationQuestion(
        id="q1",
        question="Pick many",
        context="Context",
        options=["X", "Y", "Z"],
        question_type="multi_select",
    )
    assert q.question_type == "multi_select"
    assert q.options == ["X", "Y", "Z"]


def test_validator_free_text_valid():
    """question_type='free_text' with no options succeeds."""
    q = ClarificationQuestion(
        id="q1",
        question="Describe it",
        context="Context",
        options=[],
        question_type="free_text",
    )
    assert q.question_type == "free_text"
    assert q.options == []


def test_validator_number_valid():
    """question_type='number' with appropriate min/max succeeds."""
    q = ClarificationQuestion(
        id="q1",
        question="Enter a number",
        context="Context",
        options=[],
        question_type="number",
        min=1,
        max=10,
    )
    assert q.question_type == "number"
    assert q.min == 1
    assert q.max == 10


def test_format_clarification_artifact_with_multi_select_options():
    """Test formatting artifact with selected_options (multi-select) renders both selections."""
    now = datetime.now(timezone.utc)

    q1 = ClarificationQuestion(
        id="q1",
        question="Which frameworks do you want?",
        context="Select all that apply",
        options=["A", "B", "C"],
        question_type="multi_select",
    )

    req = ClarificationRequest(
        id="req1",
        run_id="run123",
        task_id="task456",
        attempt_num=1,
        questions=[q1],
        created_at=now,
    )

    a1 = ClarificationAnswer(
        question_id="q1",
        selected_options=["A", "B"],
        answered_by="alice",
        answered_at=now,
    )

    resp = ClarificationResponse(
        request_id="req1",
        answers=[a1],
        responded_at=now,
    )

    result, start_line, line_count = format_clarification_artifact(req, resp, "step1", 1)

    assert start_line == 0
    assert line_count > 0
    assert "A, B" in result
    assert "**Answer:** A, B" in result


def test_format_clarification_artifact_with_skipped_answer():
    """Test formatting artifact with skipped=True renders skipped answer with reason."""
    now = datetime.now(timezone.utc)

    q1 = ClarificationQuestion(
        id="q1",
        question="Optional preference?",
        context="This can be skipped",
        options=["Yes", "No"],
        required=False,
    )

    req = ClarificationRequest(
        id="req1",
        run_id="run123",
        task_id="task456",
        attempt_num=1,
        questions=[q1],
        created_at=now,
    )

    a1 = ClarificationAnswer(
        question_id="q1",
        skipped=True,
        skip_reason="Not needed",
        answered_by="alice",
        answered_at=now,
    )

    resp = ClarificationResponse(
        request_id="req1",
        answers=[a1],
        responded_at=now,
    )

    result, start_line, line_count = format_clarification_artifact(req, resp, "step1", 1)

    assert start_line == 0
    assert line_count > 0
    assert "(skipped)" in result
    assert "Not needed" in result


# --- compress_clarifications tests ---


def _make_request(
    questions: list[ClarificationQuestion], req_id: str = "req1"
) -> ClarificationRequest:
    return ClarificationRequest(
        id=req_id,
        run_id="run123",
        task_id="task456",
        attempt_num=1,
        questions=questions,
        created_at=datetime.now(timezone.utc),
    )


def _make_response(
    answers: list[ClarificationAnswer], req_id: str = "req1"
) -> ClarificationResponse:
    return ClarificationResponse(
        request_id=req_id,
        answers=answers,
        responded_at=datetime.now(timezone.utc),
    )


def test_compress_clarifications_returns_compressed_decisions():
    """compress_clarifications extracts question, decision, rationale from Q&A."""
    now = datetime.now(timezone.utc)
    q1 = ClarificationQuestion(
        id="q1",
        question="Which framework?",
        context="Need to choose frontend stack",
        options=["React", "Vue"],
    )
    req = _make_request([q1])
    a1 = ClarificationAnswer(
        question_id="q1",
        selected_option="React",
        answered_by="alice",
        answered_at=now,
    )
    resp = _make_response([a1])

    result = compress_clarifications(req, resp)

    assert isinstance(result, CompressedDecisions)
    assert result.source_request_id == "req1"
    assert len(result.decisions) == 1
    d = result.decisions[0]
    assert isinstance(d, CompressedDecision)
    assert d.question == "Which framework?"
    assert d.decision == "React"
    assert d.rationale == "Need to choose frontend stack"


def test_compress_clarifications_free_text_answer():
    """compress_clarifications uses free_text as decision for free text answers."""
    now = datetime.now(timezone.utc)
    q1 = ClarificationQuestion(
        id="q1",
        question="Describe the feature",
        context="Requirements context",
        options=["Option A", "Option B", "Other"],
    )
    req = _make_request([q1])
    a1 = ClarificationAnswer(
        question_id="q1",
        free_text="Build a multi-tenant auth system",
        answered_by="bob",
        answered_at=now,
    )
    resp = _make_response([a1])

    result = compress_clarifications(req, resp)

    assert len(result.decisions) == 1
    assert result.decisions[0].decision == "Build a multi-tenant auth system"


def test_compress_clarifications_multi_select():
    """compress_clarifications joins multi-select options with comma."""
    now = datetime.now(timezone.utc)
    q1 = ClarificationQuestion(
        id="q1",
        question="Which features?",
        context="Select all required features",
        options=["Auth", "Payments", "Analytics"],
        question_type="multi_select",
    )
    req = _make_request([q1])
    a1 = ClarificationAnswer(
        question_id="q1",
        selected_options=["Auth", "Payments"],
        answered_by="alice",
        answered_at=now,
    )
    resp = _make_response([a1])

    result = compress_clarifications(req, resp)

    assert len(result.decisions) == 1
    assert result.decisions[0].decision == "Auth, Payments"


def test_compress_clarifications_skipped_answer():
    """compress_clarifications records (skipped) with reason for skipped answers."""
    now = datetime.now(timezone.utc)
    q1 = ClarificationQuestion(
        id="q1",
        question="Optional preference?",
        context="Not critical",
        options=["Yes", "No"],
        required=False,
    )
    req = _make_request([q1])
    a1 = ClarificationAnswer(
        question_id="q1",
        skipped=True,
        skip_reason="Not relevant now",
        answered_by="alice",
        answered_at=now,
    )
    resp = _make_response([a1])

    result = compress_clarifications(req, resp)

    assert len(result.decisions) == 1
    assert "(skipped)" in result.decisions[0].decision
    assert "Not relevant now" in result.decisions[0].decision


def test_compress_clarifications_multiple_questions():
    """compress_clarifications handles multiple questions."""
    now = datetime.now(timezone.utc)
    q1 = ClarificationQuestion(id="q1", question="Q1?", context="Context1", options=["A", "B"])
    q2 = ClarificationQuestion(id="q2", question="Q2?", context="Context2", options=["X", "Y"])
    req = _make_request([q1, q2])
    answers = [
        ClarificationAnswer(
            question_id="q1", selected_option="A", answered_by="alice", answered_at=now
        ),
        ClarificationAnswer(
            question_id="q2", selected_option="Y", answered_by="alice", answered_at=now
        ),
    ]
    resp = _make_response(answers)

    result = compress_clarifications(req, resp)

    assert len(result.decisions) == 2
    assert result.decisions[0].question == "Q1?"
    assert result.decisions[0].decision == "A"
    assert result.decisions[1].question == "Q2?"
    assert result.decisions[1].decision == "Y"


def test_decisions_from_config_reads_accumulated_task_scoped_rounds() -> None:
    config = {
        "_compressed_decisions_by_task": {
            "task-1": {
                "request_ids": ["req-1", "req-2"],
                "decisions": [
                    {"question": "First?", "decision": "A", "rationale": "one"},
                    {"question": "Second?", "decision": "B", "rationale": "two"},
                ],
            }
        },
        "_compressed_decisions": [{"question": "Latest?", "decision": "B", "rationale": "two"}],
        "_compressed_decisions_request_id": "req-2",
    }

    task_decisions = decisions_from_config(config, task_id="task-1")
    unrelated = decisions_from_config(config, task_id="task-2")

    assert task_decisions is not None
    assert [decision.decision for decision in task_decisions.decisions] == ["A", "B"]
    assert task_decisions.source_request_id == "req-2"
    assert unrelated is None


def test_decisions_from_config_keeps_legacy_unscoped_configs_readable() -> None:
    legacy = {
        "_compressed_decisions": [
            {"question": "Legacy?", "decision": "Yes", "rationale": "old run"}
        ],
        "_compressed_decisions_request_id": "legacy-req",
    }

    decisions = decisions_from_config(legacy, task_id="task-1")

    assert decisions is not None
    assert decisions.source_request_id == "legacy-req"
    assert decisions.decisions[0].decision == "Yes"


@pytest.mark.parametrize(
    ("question", "answers", "message"),
    [
        (
            ClarificationQuestion(
                id="q1", question="Required?", context="Need it", options=["A", "B"]
            ),
            [],
            "required question",
        ),
        (
            ClarificationQuestion(id="q1", question="Pick?", context="Need it", options=["A", "B"]),
            [
                ClarificationAnswer(
                    question_id="unknown",
                    selected_option="A",
                    answered_by="user",
                    answered_at=datetime.now(timezone.utc),
                )
            ],
            "unknown question",
        ),
        (
            ClarificationQuestion(id="q1", question="Pick?", context="Need it", options=["A", "B"]),
            [
                ClarificationAnswer(
                    question_id="q1",
                    selected_option="C",
                    answered_by="user",
                    answered_at=datetime.now(timezone.utc),
                )
            ],
            "listed option",
        ),
        (
            ClarificationQuestion(
                id="q1",
                question="How many?",
                context="Need it",
                options=[],
                question_type="number",
                min=1,
                max=3,
            ),
            [
                ClarificationAnswer(
                    question_id="q1",
                    free_text="4",
                    answered_by="user",
                    answered_at=datetime.now(timezone.utc),
                )
            ],
            "at most 3",
        ),
        (
            ClarificationQuestion(
                id="q1", question="Required?", context="Need it", options=["A", "B"]
            ),
            [
                ClarificationAnswer(
                    question_id="q1",
                    skipped=True,
                    skip_reason="Prefer not to say",
                    answered_by="user",
                    answered_at=datetime.now(timezone.utc),
                )
            ],
            "required question",
        ),
    ],
)
def test_validate_clarification_answers_rejects_invalid_semantics(
    question: ClarificationQuestion,
    answers: list[ClarificationAnswer],
    message: str,
) -> None:
    with pytest.raises(ClarificationValidationError, match=message):
        validate_clarification_answers([question], answers)


_ANSWER_SHAPES = {
    "one": ClarificationQuestion(
        id="q", question="?", context="c", options=["A", "B"], allow_other=False
    ),
    "one_or_other": ClarificationQuestion(
        id="q", question="?", context="c", options=["A", "B"], allow_other=True
    ),
    "many": ClarificationQuestion(
        id="q", question="?", context="c", options=["A", "B"], question_type="multi_select"
    ),
    "text": ClarificationQuestion(
        id="q", question="?", context="c", options=[], question_type="free_text"
    ),
    "number": ClarificationQuestion(
        id="q", question="?", context="c", options=[], question_type="number", min=1, max=3
    ),
    "optional": ClarificationQuestion(
        id="q", question="?", context="c", options=["A", "B"], required=False
    ),
}


@pytest.mark.parametrize(
    ("shape", "answer", "error"),
    [
        ("one", {"selected_option": "A"}, None),
        ("one", {"free_text": "mine"}, "selected option"),
        ("one", {}, "exactly one answer"),
        ("one", {"selected_option": "A", "free_text": "mine"}, "exactly one answer"),
        ("one", {"selected_option": "A", "skip_reason": "why"}, "not skipped"),
        ("one_or_other", {"free_text": "mine"}, None),
        ("one_or_other", {"free_text": "  "}, "blank"),
        ("many", {"selected_options": ["B", "A"]}, None),
        ("many", {"selected_options": []}, "at least one"),
        ("many", {"selected_options": ["A", "A"]}, "duplicate"),
        ("many", {"selected_options": ["A", "C"]}, "listed options"),
        ("many", {"selected_option": "A"}, "selected options"),
        ("text", {"free_text": "words"}, None),
        ("text", {"selected_option": "A"}, "free-text"),
        ("number", {"free_text": "2.5"}, None),
        ("number", {"free_text": "two"}, "numeric"),
        ("number", {"free_text": "nan"}, "finite"),
        ("number", {"free_text": "0"}, "at least 1"),
        ("number", {"selected_option": "2"}, "numeric"),
        ("optional", {"skipped": True, "skip_reason": "later"}, None),
        ("optional", {"skipped": True}, "skip reason"),
        ("optional", {"skipped": True, "skip_reason": "later", "free_text": "x"}, "cannot also"),
    ],
)
def test_clarification_answer_must_fit_its_question(
    shape: str, answer: dict[str, Any], error: str | None
) -> None:
    given = ClarificationAnswer(
        question_id="q", answered_by="user", answered_at=datetime.now(timezone.utc), **answer
    )
    if error is None:
        validate_clarification_answers([_ANSWER_SHAPES[shape]], [given])
        return
    with pytest.raises(ClarificationValidationError, match=error):
        validate_clarification_answers([_ANSWER_SHAPES[shape]], [given])


def test_clarification_question_is_answered_once() -> None:
    given = ClarificationAnswer(
        question_id="q",
        selected_option="A",
        answered_by="user",
        answered_at=datetime.now(timezone.utc),
    )
    with pytest.raises(ClarificationValidationError, match="duplicate answer"):
        validate_clarification_answers([_ANSWER_SHAPES["one"]], [given, given])


def test_compress_clarifications_unanswered_question_omitted():
    """compress_clarifications omits questions with no matching answer."""
    now = datetime.now(timezone.utc)
    q1 = ClarificationQuestion(id="q1", question="Q1?", context="C1", options=["A", "B"])
    q2 = ClarificationQuestion(id="q2", question="Q2?", context="C2", options=["X", "Y"])
    req = _make_request([q1, q2])
    # Only answer q1
    answers = [
        ClarificationAnswer(
            question_id="q1", selected_option="A", answered_by="alice", answered_at=now
        ),
    ]
    resp = _make_response(answers)

    result = compress_clarifications(req, resp)

    assert len(result.decisions) == 1
    assert result.decisions[0].question == "Q1?"


def test_compress_clarifications_archive_vs_decisions():
    """format_clarification_artifact (archive) retains full Q&A; compress_clarifications gives compact decisions."""
    now = datetime.now(timezone.utc)
    q1 = ClarificationQuestion(
        id="q1",
        question="Which DB?",
        context="Choose the database backend",
        options=["PostgreSQL", "MySQL"],
    )
    req = _make_request([q1])
    a1 = ClarificationAnswer(
        question_id="q1",
        selected_option="PostgreSQL",
        answered_by="alice",
        answered_at=now,
    )
    resp = _make_response([a1])

    # Archive retains full Q&A
    archive_text, _, _ = format_clarification_artifact(req, resp, "step1", 1)
    assert "**Answered by:** alice" in archive_text
    assert f"**Answered at:** {now.isoformat()}" in archive_text
    assert "**Options:**" in archive_text

    # Decisions give compact form
    decisions = compress_clarifications(req, resp)
    assert len(decisions.decisions) == 1
    d = decisions.decisions[0]
    assert d.question == "Which DB?"
    assert d.decision == "PostgreSQL"
    assert d.rationale == "Choose the database backend"
    # Compact form does not contain metadata like "answered_by"
    assert not hasattr(d, "answered_by")
