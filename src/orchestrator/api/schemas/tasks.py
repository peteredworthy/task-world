"""Task API schemas."""

from pydantic import field_validator

from orchestrator.api.schemas.base import ApiModel
from orchestrator.config.enums import ChecklistStatus
from orchestrator.config.models import MCPServerConfig


class ChecklistItemSchema(ApiModel):
    req_id: str
    desc: str
    priority: str
    status: str
    note: str | None = None
    grade: str | None = None
    grade_reason: str | None = None


class ModelTokenUsageSchema(ApiModel):
    model: str
    gen_ai_usage_cache_read_input_tokens: int = 0
    gen_ai_usage_cache_creation_input_tokens: int = 0
    gen_ai_usage_input_tokens: int = 0
    gen_ai_usage_output_tokens: int = 0
    gen_ai_usage_reasoning_output_tokens: int = 0
    gen_ai_response_finish_reasons: list[str] = []
    cost_usd: float = 0.0
    latency_ms: int = 0
    rate_missing: bool = False


class TransitionResponse(ApiModel):
    success: bool
    new_status: str
    error: str | None = None


_VALID_CHECKLIST_STATUSES = [e.value for e in ChecklistStatus]
_VALID_GRADES = ["A", "B", "C", "D", "F"]


class UpdateChecklistRequest(ApiModel):
    status: str
    note: str | None = None

    @field_validator("status", mode="before")
    @classmethod
    def validate_status(cls, v: str) -> str:
        lowered = v.lower()
        if lowered not in _VALID_CHECKLIST_STATUSES:
            raise ValueError(
                f"Invalid status '{v}'. Valid options: {', '.join(_VALID_CHECKLIST_STATUSES)}"
            )
        return lowered


class SetGradeRequest(ApiModel):
    grade: str
    grade_reason: str | None = None

    @field_validator("grade", mode="before")
    @classmethod
    def validate_grade(cls, v: str) -> str:
        upper = v.upper()
        if upper not in _VALID_GRADES:
            raise ValueError(f"Invalid grade '{v}'. Valid options: {', '.join(_VALID_GRADES)}")
        return upper


class CallbackInstructions(ApiModel):
    """Instructions for external agents to call back to the orchestrator."""

    run_id: str
    task_id: str
    api_base_url: str
    rest_instructions: str
    mcp_instructions: str
    mcp_servers: list[MCPServerConfig] | None = None


class ApproveTaskRequest(ApiModel):
    comment: str | None = None


class RejectTaskRequest(ApiModel):
    reason: str | None = None
