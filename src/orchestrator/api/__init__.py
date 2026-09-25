"""FastAPI application for the orchestrator."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.api.app import (
    advance_graph_archival_maintenance_once,
    cleanup_startup_worktrees_once,
    create_app,
    run_graph_archival_maintenance,
    run_graph_startup_recovery_once,
)
from orchestrator.api.deps import (
    get_artifact_garbage_collector,
    get_artifact_store_resolver,
    get_codex_models_fn,
    get_reliable_plan_qualifier,
    get_connection_manager,
    get_crash_barrier_status_reader,
    get_runner_executor,
)
from orchestrator.api.metrics import PRICING, CostEstimate, estimate_cost
from orchestrator.api.mcp.clarification_tools import validate_clarification_question_payloads
from orchestrator.api.presenters import (
    build_expired_lease_rows as _present_expired_lease_rows,
    build_graph_health_response as _present_graph_health_response,
    build_graph_patch_attempts_response as _present_graph_patch_attempts_response,
    build_run_evidence_digest_response,
    compute_cost_rollup,
    compute_run_totals_from_attempts,
    present_graph_regions,
    present_graph_regions_from_events,
    present_graph_regions_from_projection,
    present_graph_regions_from_view,
    present_graph_decisions,
    present_graph_decisions_from_events,
    present_graph_decisions_from_snapshot,
    present_graph_scheduler,
    present_graph_scheduler_from_events,
    present_graph_scheduler_from_snapshot,
    present_graph_topology,
    present_graph_topology_from_events,
    present_graph_topology_from_projection,
    present_graph_topology_from_view,
    present_graph_file_state_report,
    present_graph_health,
    present_graph_health_from_events,
    present_graph_node_detail,
    present_graph_node_detail_from_summary,
    present_graph_patch_attempts,
    present_graph_patch_attempts_from_events,
    run_to_trace_response,
    token_usage_to_schema,
)
from orchestrator.api.schemas.cost_rollup import (
    CostRollupDimension,
    CostRollupFact,
    CostRollupFilters,
    CostRollupResponse,
    CostRollupRow,
)
from orchestrator.api.schemas.base import ApiModel
from orchestrator.api.schemas.envfiles import CopyBackRequest, RevertEnvFileRequest
from orchestrator.api.schemas.repos import AddRepoRequest
from orchestrator.api.schemas.review import FilePrune, PruneSelection, RevertFileRequest
from orchestrator.api.schemas.runs import (
    BackwardTransitionRequest,
    CreateRunRequest,
    EvidenceBundleSchema,
    InvalidEvidenceItem,
    RepresentativeNodeEvidence,
    RunEvidenceResponse,
    RunEvidenceDigestMetrics,
    RunEvidenceDigestResponse,
    RunEvidenceDigestRunSummary,
    RunEvidenceDigestScheduler,
    MergeBackRequest,
    RecoverRequest,
    RecoverResponse,
    ResumeRunRequest,
    PauseRunRequest,
    RunTracePhase,
    RunTraceResponse,
    get_agent_runner_display_name,
    get_agent_runner_icon,
)
from orchestrator.api.schemas.tasks import (
    ActionLogSchema,
    CallbackInstructions,
    SetGradeRequest,
    TurnMetricsSchema,
    UpdateChecklistRequest,
)

__all__ = [
    "run_graph_startup_recovery_once",
    "AddRepoRequest",
    "ApiModel",
    "ActionLogSchema",
    "BackwardTransitionRequest",
    "CallbackInstructions",
    "CopyBackRequest",
    "CostEstimate",
    "CostRollupDimension",
    "CostRollupFact",
    "CostRollupFilters",
    "CostRollupResponse",
    "CostRollupRow",
    "CreateRunRequest",
    "EvidenceBundleSchema",
    "InvalidEvidenceItem",
    "FilePrune",
    "MergeBackRequest",
    "PRICING",
    "RepresentativeNodeEvidence",
    "build_run_evidence_digest_response",
    "PruneSelection",
    "RecoverRequest",
    "RecoverResponse",
    "ResumeRunRequest",
    "PauseRunRequest",
    "RunEvidenceDigestMetrics",
    "RunEvidenceDigestResponse",
    "RunEvidenceDigestRunSummary",
    "RunEvidenceDigestScheduler",
    "RunEvidenceResponse",
    "RunTracePhase",
    "RunTraceResponse",
    "RevertEnvFileRequest",
    "RevertFileRequest",
    "SetGradeRequest",
    "TurnMetricsSchema",
    "UpdateChecklistRequest",
    "create_app",
    "advance_graph_archival_maintenance_once",
    "cleanup_startup_worktrees_once",
    "activity_payload_for_mode",
    "run_graph_archival_maintenance",
    "compute_run_totals_from_attempts",
    "compute_cost_rollup",
    "present_graph_regions",
    "present_graph_regions_from_events",
    "present_graph_regions_from_projection",
    "present_graph_regions_from_view",
    "present_graph_decisions",
    "present_graph_decisions_from_events",
    "present_graph_decisions_from_snapshot",
    "present_graph_scheduler",
    "present_graph_scheduler_from_events",
    "present_graph_scheduler_from_snapshot",
    "present_graph_topology",
    "present_graph_topology_from_events",
    "present_graph_topology_from_projection",
    "present_graph_topology_from_view",
    "present_graph_file_state_report",
    "present_graph_health",
    "present_graph_health_from_events",
    "present_graph_node_detail",
    "present_graph_node_detail_from_summary",
    "present_graph_patch_attempts",
    "present_graph_patch_attempts_from_events",
    "estimate_cost",
    "build_graph_patch_attempts_response",
    "graph_event_payload",
    "build_graph_health_response",
    "build_expired_lease_rows",
    "build_final_invariant_blockers_response",
    "build_graph_regions_response",
    "build_graph_topology_response",
    "build_scheduler_view_response",
    "build_scheduler_view_response_from_snapshot",
    "build_decision_view_response",
    "build_decision_view_response_from_snapshot",
    "get_codex_models_fn",
    "get_reliable_plan_qualifier",
    "get_artifact_store_resolver",
    "get_artifact_garbage_collector",
    "get_agent_runner_display_name",
    "get_agent_runner_icon",
    "get_connection_manager",
    "get_crash_barrier_status_reader",
    "get_runner_executor",
    "load_cost_rollup_facts",
    "is_clarification_pause_reason",
    "run_to_trace_response",
    "token_usage_to_schema",
    "validate_clarification_question_payloads",
    "is_supported_repository_url",
    "is_supported_model_base_url",
]

# Symbols in this dict are lazy-loaded from routers.tasks to avoid circular
# imports at module-load time (routers.tasks imports from api.deps etc.).
_TASKS_ROUTER_SYMBOLS = {
    "router",
    "get_attempt_logs",
    "get_task",
    "_looks_like_ndjson_agent_stream",
    "_parse_action_log_from_raw",
}

_MCP_SYMBOLS = {"ORCHESTRATOR_TOOLS", "ToolHandler"}
_MCP_SERVER_SYMBOLS = {"OrchestratorMCPServer", "ALL_TOOLS"}
_MCP_GRAPH_DISPATCHER_SYMBOLS = {"GraphMcpDispatcher"}

# Pure helpers from graph router + runs router, exposed here so tests don't
# reach into orchestrator.api.routers.* sub-packages directly.
_GRAPH_ROUTER_SYMBOLS = {
    "build_graph_projection_response_from_snapshot",
    "build_final_invariant_blockers_response",
    "build_graph_patch_attempts_response",
    "build_graph_health_response",
    "build_graph_projection_response",
    "build_graph_regions_response",
    "build_graph_topology_response",
    "build_scheduler_view_response",
    "build_scheduler_view_response_from_snapshot",
    "build_node_detail_response",
    "build_node_detail_response_from_summary",
}
_RUNS_ROUTER_SYMBOLS = {"_graph_backed_run_ids_from_rows"}
_CLARIFICATION_ROUTER_SYMBOLS = {"is_clarification_pause_reason"}


def build_graph_patch_attempts_response(*args: Any, **kwargs: Any) -> Any:
    return _present_graph_patch_attempts_response(*args, **kwargs)


def graph_event_payload(*args: Any, **kwargs: Any) -> Any:
    import orchestrator.api.routers.graph as _graph_router  # noqa: PLC0415

    return _graph_router.graph_event_payload(*args, **kwargs)


def activity_payload_for_mode(*args: Any, **kwargs: Any) -> Any:
    import orchestrator.api.routers.runs as _runs_router  # noqa: PLC0415

    return _runs_router.activity_payload_for_mode(*args, **kwargs)


def build_graph_health_response(*args: Any, **kwargs: Any) -> Any:
    return _present_graph_health_response(*args, **kwargs)


def build_expired_lease_rows(*args: Any, **kwargs: Any) -> Any:
    return _present_expired_lease_rows(*args, **kwargs)


def build_final_invariant_blockers_response(*args: Any, **kwargs: Any) -> Any:
    import orchestrator.api.routers.graph as _graph_router  # noqa: PLC0415

    return _graph_router.build_final_invariant_blockers_response(*args, **kwargs)


def build_graph_regions_response(*args: Any, **kwargs: Any) -> Any:
    return present_graph_regions_from_events(*args, **kwargs)


def build_graph_topology_response(*args: Any, **kwargs: Any) -> Any:
    return present_graph_topology_from_events(*args, **kwargs)


def build_scheduler_view_response(*args: Any, **kwargs: Any) -> Any:
    return present_graph_scheduler_from_events(*args, **kwargs)


def build_scheduler_view_response_from_snapshot(*args: Any, **kwargs: Any) -> Any:
    return present_graph_scheduler_from_snapshot(*args, **kwargs)


def build_decision_view_response(*args: Any, **kwargs: Any) -> Any:
    return present_graph_decisions_from_events(*args, **kwargs)


def build_decision_view_response_from_snapshot(*args: Any, **kwargs: Any) -> Any:
    return present_graph_decisions_from_snapshot(*args, **kwargs)


def is_clarification_pause_reason(*args: Any, **kwargs: Any) -> Any:
    import orchestrator.api.routers.clarifications as _clarifications_router  # noqa: PLC0415

    return _clarifications_router.is_clarification_pause_reason(*args, **kwargs)


def is_supported_repository_url(value: str) -> bool:
    """Return whether a repository URL uses a supported clone form."""
    from orchestrator.api.routers.repos import (  # noqa: PLC0415
        is_supported_repository_url as _is_supported_repository_url,
    )

    return _is_supported_repository_url(value)


def is_supported_model_base_url(value: str) -> bool:
    """Return whether model discovery may use the supplied URL."""
    from orchestrator.api.routers.runners import (  # noqa: PLC0415
        is_supported_model_base_url as _is_supported_model_base_url,
    )

    return _is_supported_model_base_url(value)


async def load_cost_rollup_facts(
    session: AsyncSession,
    filters: CostRollupFilters,
    *,
    max_facts: int | None = None,
) -> list[CostRollupFact]:
    """Load canonical graph usage facts through the public API module."""
    from orchestrator.api.routers.cost_rollup import (  # noqa: PLC0415
        load_cost_rollup_facts as _load_cost_rollup_facts,
    )

    if max_facts is None:
        return await _load_cost_rollup_facts(session, filters)
    return await _load_cost_rollup_facts(session, filters, max_facts=max_facts)


def __getattr__(name: str) -> object:
    if name in _TASKS_ROUTER_SYMBOLS:
        import orchestrator.api.routers.tasks as _tasks  # noqa: PLC0415

        return getattr(_tasks, name)
    if name in _MCP_SYMBOLS:
        import orchestrator.api.mcp.tools as _mcp_tools  # noqa: PLC0415

        return getattr(_mcp_tools, name)
    if name in _MCP_SERVER_SYMBOLS:
        import orchestrator.api.mcp.server as _mcp_server  # noqa: PLC0415

        return getattr(_mcp_server, name)
    if name in _MCP_GRAPH_DISPATCHER_SYMBOLS:
        import orchestrator.api.mcp.graph_dispatcher as _mcp_graph_dispatcher  # noqa: PLC0415

        return getattr(_mcp_graph_dispatcher, name)
    if name in _GRAPH_ROUTER_SYMBOLS:
        import orchestrator.api.routers.graph as _graph_router  # noqa: PLC0415

        return getattr(_graph_router, name)
    if name in _RUNS_ROUTER_SYMBOLS:
        import orchestrator.api.routers.runs as _runs_router  # noqa: PLC0415

        return getattr(_runs_router, name)
    if name in _CLARIFICATION_ROUTER_SYMBOLS:
        import orchestrator.api.routers.clarifications as _clarifications_router  # noqa: PLC0415

        return getattr(_clarifications_router, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
