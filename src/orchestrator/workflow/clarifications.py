"""Clarification models and artifact generation (pure functions)."""

from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, model_validator

from orchestrator.config import resolve_plain_variables


class ClarificationValidationError(ValueError):
    """Clarification questions or answers do not satisfy their contract."""


class ClarificationConflictError(RuntimeError):
    """A clarification response targets stale or unrelated durable state."""


class ClarificationQuestion(BaseModel):
    """A question from the builder needing human input."""

    id: str = ""
    question: str = ""
    context: str = ""
    options: list[str] = []  # Multi-choice options (2-4)
    question_type: Literal["single_select", "multi_select", "free_text", "number"] = "single_select"
    allow_other: bool = True
    required: bool = True
    min: float | None = None
    max: float | None = None
    placeholder: str | None = None

    @model_validator(mode="after")
    def validate_options_for_type(self) -> "ClarificationQuestion":
        if self.question_type in ("single_select", "multi_select"):
            if not self.options:
                raise ValueError(
                    f"'options' must be non-empty for question_type={self.question_type!r}"
                )
        else:  # free_text, number
            if self.options:
                raise ValueError(
                    f"'options' must be empty for question_type={self.question_type!r}"
                )
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("'min' must be <= 'max'")
        return self


class ClarificationAnswer(BaseModel):
    """Human's answer to a clarification question."""

    question_id: str
    selected_option: str | None = None
    free_text: str | None = None
    answered_by: str
    answered_at: datetime
    selected_options: list[str] | None = None
    skipped: bool = False
    skip_reason: str | None = None


class ClarificationRequest(BaseModel):
    """A set of questions from builder needing answers."""

    id: str
    run_id: str
    task_id: str
    attempt_num: int
    questions: list[ClarificationQuestion]
    created_at: datetime
    responded_at: datetime | None = None


class ClarificationResponse(BaseModel):
    """Human's answers to a clarification request."""

    request_id: str
    answers: list[ClarificationAnswer]
    responded_at: datetime


def validate_clarification_questions(questions: list[ClarificationQuestion]) -> None:
    """Validate a clarification request at the domain boundary."""

    if not questions:
        raise ClarificationValidationError("Clarification requires at least one question")
    seen_ids: set[str] = set()
    for question in questions:
        question_id = question.id.strip()
        if not question_id:
            raise ClarificationValidationError("Clarification question id must not be blank")
        if question_id in seen_ids:
            raise ClarificationValidationError(
                f"Clarification contains duplicate question id {question.id!r}"
            )
        seen_ids.add(question_id)
        if not question.question.strip():
            raise ClarificationValidationError(
                f"Clarification question {question.id!r} must not be blank"
            )
        if any(not option.strip() for option in question.options):
            raise ClarificationValidationError(
                f"Clarification question {question.id!r} contains a blank option"
            )
        if len(set(question.options)) != len(question.options):
            raise ClarificationValidationError(
                f"Clarification question {question.id!r} contains duplicate options"
            )


def _present_answer_fields(answer: ClarificationAnswer) -> list[str]:
    present: list[str] = []
    if answer.selected_option is not None:
        present.append("selected_option")
    if answer.free_text is not None:
        present.append("free_text")
    if answer.selected_options is not None:
        present.append("selected_options")
    return present


def validate_clarification_answers(
    questions: list[ClarificationQuestion],
    answers: list[ClarificationAnswer],
) -> None:
    """Validate response coverage and answer values against authored questions."""

    questions_by_id = {question.id: question for question in questions}
    seen_ids: set[str] = set()
    for answer in answers:
        if answer.question_id in seen_ids:
            raise ClarificationValidationError(
                f"Clarification contains duplicate answer for question {answer.question_id!r}"
            )
        seen_ids.add(answer.question_id)
        question = questions_by_id.get(answer.question_id)
        if question is None:
            raise ClarificationValidationError(
                f"Clarification answer references unknown question {answer.question_id!r}"
            )

        present_fields = _present_answer_fields(answer)
        if answer.skipped:
            if question.required:
                raise ClarificationValidationError(f"Cannot skip required question {question.id!r}")
            if present_fields:
                raise ClarificationValidationError(
                    f"Skipped question {question.id!r} cannot also contain an answer"
                )
            if answer.skip_reason is None or not answer.skip_reason.strip():
                raise ClarificationValidationError(
                    f"Skipped question {question.id!r} requires a skip reason"
                )
            continue

        if answer.skip_reason is not None:
            raise ClarificationValidationError(
                f"Question {question.id!r} has a skip reason but is not skipped"
            )
        if len(present_fields) != 1:
            raise ClarificationValidationError(
                f"Question {question.id!r} requires exactly one answer value"
            )

        if question.question_type == "single_select":
            if answer.selected_option is not None:
                if answer.selected_option not in question.options:
                    raise ClarificationValidationError(
                        f"Question {question.id!r} answer must be a listed option"
                    )
            elif answer.free_text is None or not question.allow_other:
                raise ClarificationValidationError(
                    f"Question {question.id!r} requires one selected option"
                )
        elif question.question_type == "multi_select":
            if answer.selected_options is not None:
                if not answer.selected_options:
                    raise ClarificationValidationError(
                        f"Question {question.id!r} requires at least one selected option"
                    )
                if len(set(answer.selected_options)) != len(answer.selected_options):
                    raise ClarificationValidationError(
                        f"Question {question.id!r} contains duplicate selected options"
                    )
                if any(option not in question.options for option in answer.selected_options):
                    raise ClarificationValidationError(
                        f"Question {question.id!r} answers must be listed options"
                    )
            elif answer.free_text is None or not question.allow_other:
                raise ClarificationValidationError(
                    f"Question {question.id!r} requires selected options"
                )
        elif question.question_type == "free_text":
            if answer.free_text is None:
                raise ClarificationValidationError(
                    f"Question {question.id!r} requires a free-text answer"
                )
        else:
            if answer.free_text is None:
                raise ClarificationValidationError(
                    f"Question {question.id!r} requires a numeric answer"
                )
            try:
                numeric_value = float(answer.free_text)
            except ValueError as exc:
                raise ClarificationValidationError(
                    f"Question {question.id!r} requires a numeric answer"
                ) from exc
            if not isfinite(numeric_value):
                raise ClarificationValidationError(
                    f"Question {question.id!r} requires a finite numeric answer"
                )
            if question.min is not None and numeric_value < question.min:
                raise ClarificationValidationError(
                    f"Question {question.id!r} answer must be at least {question.min:g}"
                )
            if question.max is not None and numeric_value > question.max:
                raise ClarificationValidationError(
                    f"Question {question.id!r} answer must be at most {question.max:g}"
                )

        if answer.selected_option is not None and not answer.selected_option.strip():
            raise ClarificationValidationError(f"Question {question.id!r} answer must not be blank")
        if answer.free_text is not None and not answer.free_text.strip():
            raise ClarificationValidationError(f"Question {question.id!r} answer must not be blank")

    missing_required = [
        question.id for question in questions if question.required and question.id not in seen_ids
    ]
    if missing_required:
        raise ClarificationValidationError(
            "Missing answer for required question(s): " + ", ".join(missing_required)
        )


@dataclass
class CompressedDecision:
    """A single decision extracted from a Q&A pair (template-based, no LLM)."""

    question: str
    decision: str
    rationale: str


@dataclass
class CompressedDecisions:
    """Compressed decisions extracted from one clarification round."""

    decisions: list[CompressedDecision] = field(default_factory=lambda: [])
    source_request_id: str = ""


def compress_clarifications(
    request: ClarificationRequest,
    response: ClarificationResponse,
) -> CompressedDecisions:
    """Extract compact decisions from resolved Q&A (template-based, no LLM).

    Transforms raw question/answer pairs into a compact decision + rationale
    format suitable for embedding directly in downstream prompts.

    The raw Q&A is archived separately (in the artifact file); this function
    produces the compact form that prompt assembly should use.

    Pure function - no I/O.
    """
    decisions: list[CompressedDecision] = []

    for q in request.questions:
        answer = next((a for a in response.answers if a.question_id == q.id), None)
        if answer is None:
            continue

        if answer.skipped:
            reason = answer.skip_reason or ""
            decision = f"(skipped){': ' + reason if reason else ''}"
        elif answer.free_text:
            decision = answer.free_text
        elif answer.selected_options is not None:
            decision = ", ".join(answer.selected_options)
        elif answer.selected_option:
            decision = answer.selected_option
        else:
            continue

        decisions.append(
            CompressedDecision(
                question=q.question,
                decision=decision,
                rationale=q.context,
            )
        )

    return CompressedDecisions(
        decisions=decisions,
        source_request_id=request.id,
    )


def decisions_from_config(
    config: dict[str, Any], task_id: str | None = None
) -> CompressedDecisions | None:
    """Reconstruct decisions for one task from persisted run configuration.

    Task-scoped accumulated decisions take precedence. Runs created before that
    representation existed remain readable through the legacy unscoped keys.
    Returns None if the relevant key is absent or the data is malformed.
    """
    scoped: object = config.get("_compressed_decisions_by_task")
    if task_id is not None and isinstance(scoped, dict):
        scoped_map = cast(dict[object, object], scoped)
        task_entry: object = scoped_map.get(task_id)
        if not isinstance(task_entry, dict):
            return None
        task_entry_map = cast(dict[object, object], task_entry)
        raw: object = task_entry_map.get("decisions")
        request_ids: object = task_entry_map.get("request_ids")
        source_request_id = (
            request_ids[-1]
            if isinstance(request_ids, list) and request_ids and isinstance(request_ids[-1], str)
            else ""
        )
    else:
        # Old runs stored one unscoped decision list. Keep that representation
        # readable until the run records its first task-scoped clarification.
        raw = config.get("_compressed_decisions")
        source_request_id: object = config.get("_compressed_decisions_request_id", "")
    if not isinstance(raw, list):
        return None
    try:
        decisions: list[CompressedDecision] = []
        for item in cast(list[object], raw):
            if not isinstance(item, dict):
                return None
            item_map = cast(dict[object, object], item)
            decisions.append(
                CompressedDecision(
                    question=str(item_map["question"]),
                    decision=str(item_map["decision"]),
                    rationale=str(item_map["rationale"]),
                )
            )
        return CompressedDecisions(
            decisions=decisions,
            source_request_id=(source_request_id if isinstance(source_request_id, str) else ""),
        )
    except (KeyError, TypeError):
        return None


def format_clarification_artifact(
    request: ClarificationRequest,
    response: ClarificationResponse,
    step_id: str,
    clarification_number: int,
) -> tuple[str, int, int]:
    """Format clarification Q&A as markdown section for artifact file.

    Pure function - no I/O.

    Returns:
        A tuple of (text, start_line, line_count) where start_line is a
        placeholder (0) to be replaced by the caller after reading the
        current file length.
    """
    lines = [
        f"<!-- clarification-request:{request.id} -->",
        f"## Clarification {clarification_number} (Step {step_id}, Attempt {request.attempt_num})",
        f"**Requested:** {request.created_at.isoformat()}",
        "",
    ]

    for i, q in enumerate(request.questions, 1):
        answer = next((a for a in response.answers if a.question_id == q.id), None)

        lines.append(f"### Q{i}: {q.question}")
        lines.append(f"**Context:** {q.context}")
        lines.append("**Options:**")
        for j, opt in enumerate(q.options, 1):
            lines.append(f"{j}. {opt}")
        lines.append("")

        if answer:
            if answer.skipped:
                reason = answer.skip_reason or ""
                lines.append(f"**Answer:** (skipped) {reason}".rstrip())
            elif answer.free_text:
                lines.append(f"**Answer:** (custom) {answer.free_text}")
            elif answer.selected_options is not None:
                lines.append(f"**Answer:** {', '.join(answer.selected_options)}")
            elif answer.selected_option:
                lines.append(f"**Answer:** {answer.selected_option}")
            lines.append(f"**Answered by:** {answer.answered_by}")
            lines.append(f"**Answered at:** {answer.answered_at.isoformat()}")
        lines.append("")

    text = "\n".join(lines)
    line_count = text.count("\n") + (0 if text.endswith("\n") else 1)
    return text, 0, line_count


def build_artifact_header() -> str:
    """Build the header for a new clarifications artifact file."""
    return """# Clarifications Log
<!-- Auto-generated by Orchestrator. Referenced in build/verify phases. -->

"""


def resolve_artifact_path(template: str, config: dict[str, Any]) -> str:
    """Resolve {{variable}} placeholders in artifact path template.

    Pure function - no I/O.
    """
    return resolve_plain_variables(template, config)


def resolve_worktree_artifact_path(
    worktree_path: Path,
    template: str,
    config: dict[str, Any],
) -> Path:
    """Resolve an artifact path and prove its target remains in the worktree."""

    rendered = resolve_artifact_path(template, config)
    relative = Path(rendered)
    if relative.is_absolute():
        raise ClarificationValidationError("Clarification artifact path must be relative")
    if ".." in relative.parts:
        raise ClarificationValidationError(
            "Clarification artifact path must not contain parent traversal"
        )
    root = worktree_path.resolve(strict=True)
    resolved = (root / relative).resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ClarificationValidationError(
            "Clarification artifact path escapes the run worktree"
        ) from exc
    return resolved
