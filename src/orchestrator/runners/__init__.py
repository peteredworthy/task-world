"""Agent runner integrations for the orchestrator."""

from __future__ import annotations

from typing import TYPE_CHECKING

from orchestrator.config import (
    FailureCategory,
    FailureNextAction,
)

# Agent interface and types
from orchestrator.runners.interface import AgentRunner
from orchestrator.runners.errors import (
    AgentConfigError as AgentConfigError,
    AgentExecutionError,
    AgentNotAvailableError,
    AgentRateLimitError,
    AgentTimeoutError,
    SubmissionRejectedError,
    SubmissionRepairExhaustedError,
)
from orchestrator.runners.types import (
    AgentMetadataCallback,
    AgentRunnerInfo,
    BroadcastCallback,
    ChecklistUpdateCallback,
    EscalationCallback,
    ExecutionContext,
    ExecutionMetrics,
    ExecutionResult,
    FailureDiagnostic,
    GradeCallback,
    GraphPatchCallback,
    ClarificationCallback,
    LogLineCallback,
    RunnerRuntimeObservationCapability,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
    RunnerExecutionClosure,
    SubmissionContract,
    SubmissionAcknowledgement,
    SubmissionRejectionCategory,
    SubmissionRejectionEvidence,
    SubmissionOutputContract,
    SubmissionInvocation,
    submission_rejection_requires_stop,
    SubmitCallback,
)
from orchestrator.runners.submission import (
    is_advisory_submission,
    is_decision_submission,
    submission_prompt_instruction,
    submission_tool_input_schema,
    validate_submission_arguments,
)
from orchestrator.runners.planner_tools import (
    GRAPH_PLANNER_TOOL_ORDER as GRAPH_PLANNER_TOOL_ORDER,
    REGISTERED_GRAPH_PLANNER_TOOL_NAMES as REGISTERED_GRAPH_PLANNER_TOOL_NAMES,
    RELIABLE_PLAN_REQUIRED_TOOL_NAMES as RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
    ReliablePlanToolPreflightError as ReliablePlanToolPreflightError,
    is_reliable_plan_planner as is_reliable_plan_planner,
    resolve_graph_planner_tools as resolve_graph_planner_tools,
    resolve_dispatch_tools as resolve_dispatch_tools,
    validate_reliable_plan_tool_names as validate_reliable_plan_tool_names,
    validate_reliable_plan_tool_specs as validate_reliable_plan_tool_specs,
)
from orchestrator.runners.graph_tool_routing import (
    route_tool_call as route_graph_tool_call,
)
from orchestrator.runners.graph_tool_catalog import (
    ATTACH_CHECK_TOOL as ATTACH_CHECK_TOOL,
    ATTACH_VERIFIER_TOOL as ATTACH_VERIFIER_TOOL,
    CONSTRUCT_RELIABLE_PLAN_REGION_TOOL as CONSTRUCT_RELIABLE_PLAN_REGION_TOOL,
    CREATE_CORRECTIVE_REGION_TOOL as CREATE_CORRECTIVE_REGION_TOOL,
    CREATE_DISCOVERY_REGION_TOOL as CREATE_DISCOVERY_REGION_TOOL,
    CREATE_EFFECTFUL_BATCH_TOOL as CREATE_EFFECTFUL_BATCH_TOOL,
    CREATE_GAP_PLANNER_TOOL as CREATE_GAP_PLANNER_TOOL,
    CREATE_JOIN_TOOL as CREATE_JOIN_TOOL,
    CREATE_PLAN_VERIFICATION_TOOL as CREATE_PLAN_VERIFICATION_TOOL,
    CREATE_SUCCESSOR_PLANNER_TOOL as CREATE_SUCCESSOR_PLANNER_TOOL,
    CREATE_WORK_REGION_TOOL as CREATE_WORK_REGION_TOOL,
    GRADE_TOOL as GRADE_TOOL,
    GraphCallbackToolSpec as GraphCallbackToolSpec,
    GraphToolSpec as GraphToolSpec,
    REQUEST_CLARIFICATION_TOOL as REQUEST_CLARIFICATION_TOOL,
    REQUEST_GATE_TOOL as REQUEST_GATE_TOOL,
    RETIRE_OR_SUPERSEDE_TOOL as RETIRE_OR_SUPERSEDE_TOOL,
    SUBMIT_TOOL as SUBMIT_TOOL,
    SUBMIT_GRAPH_PATCH_TOOL as SUBMIT_GRAPH_PATCH_TOOL,
    SubmissionToolSpec as SubmissionToolSpec,
    SubmitGraphPatchToolSpec as SubmitGraphPatchToolSpec,
)
from orchestrator.runners.agent_factory import (
    create as create_agent_runner,
    get_graph_capable_agent_runner_types,
    is_graph_capable_configuration,
    get_registered_agent_runner_types,
)

# Agent discovery
from orchestrator.runners.agents import discover as discover_agents

# Concrete agent implementations
from orchestrator.runners.agents.claude_cli.agent import (
    CLIAgent,
    ClaudeCliQuotaAgent,
    is_owned_terminal_answer_stop,
)
from orchestrator.runners.agents.claude_cli.factory import create_cli_agent
from orchestrator.runners.agents.claude_cli.config import cli_config_for_command
from orchestrator.runners.agents.mock.agent import MockAgent, MockBehavior
from orchestrator.runners.agents.claude_cli.parser import (
    RATE_LIMIT_PATTERN,
    RATE_LIMIT_RESET_PATTERN,
    ClaudeStreamParser,
    parse_reset_time,
)
from orchestrator.runners.agents.claude_cli.subagents import load_sub_agents
from orchestrator.runners.agents.codex.parser import CodexStreamParser

# OpenHands agent and helpers
# NOTE: OpenHandsAgent is loaded lazily via __getattr__ to avoid eager openhands.sdk import
from orchestrator.runners.agents.openhands.common import (
    CallbackRegistry,
    CompleteRecoveryExecutor,
    DOCKER_OPENHANDS_RECOVERY_TOOL_NAME,
    DEFAULT_OPENHANDS_TOOLS,
    GetRequirementsExecutor,
    OPENHANDS_TOOL_IMPORTS,
    SetGradeExecutor,
    SubmitExecutor,
    UpdateChecklistExecutor,
    ValidateRoutineExecutor,
    build_openhands_prompt,
    build_openhands_execution_result,
    extract_metrics,
    register_builtin_tools,
)
# NOTE: DockerOpenHandsAgent is loaded lazily via __getattr__ to avoid eager openhands.sdk import

# Codex agent and helpers
from orchestrator.runners.agents.codex.agent import (
    CodexCommandExecutionReceipt,
    CodexDynamicToolReceipt,
    CodexServerAgent,
    RealStdioTransport,
    build_codex_app_server_launch,
)
from orchestrator.runners.agents.codex.common import (
    CODEX_SERVER_TOOL_ALLOWLIST,
    JsonRpcTransport,
    build_codex_server_prompt,
    build_dynamic_tool_call_response,
    build_dynamic_tool_specs,
    build_execution_result,
    build_jsonrpc_request,
    enforce_tool_allowlist,
    extract_agent_message_delta,
    extract_codex_model_ids,
    extract_dynamic_tool_call,
    extract_item_activity_line,
    extract_token_usage_update,
    extract_tool_call_from_notification,
    extract_turn_error,
    extract_turn_finish_reasons,
    extract_turn_usage,
    fetch_codex_models,
    is_allowed_tool,
    normalize_codex_metrics,
    normalize_codex_output_lines,
    route_tool_call,
    select_preferred_codex_model,
    validate_codex_model_selection,
)

# Scaffolding and Profiles
from orchestrator.runners.scaffolding import (
    RoutineFilesResult as RoutineFilesResult,
    ScaffoldingError,
    ScaffoldingSpec,
    copy_routine_files_git as copy_routine_files_git,
    copy_routine_files_local as copy_routine_files_local,
    copy_scaffolding,
    ensure_gitignore,
)
from orchestrator.runners.profiles import (
    AgentConfigModel,
    AgentNameConflictError,
    AgentNoDefaultPromptError,
    AgentNotFoundError,
    AgentSchema,
    AgentService,
    CreateAgentRequest,
    UpdateAgentRequest,
)
from orchestrator.runners.profiles.resolution import get_agent_system_prompt, resolve_agent_name
from orchestrator.runners.profiles.service import seed_default_agents

# Cost rates
from orchestrator.runners.costs import (
    ModelCostResolution,
    calculate_model_usage_cost,
    load_cost_table,
    resolve_model_costs,
)

# Execution infrastructure
from orchestrator.runners.execution import (
    AttemptStore,
    EventBroadcaster,
    PhaseHandler,
)
from orchestrator.runners.output_batcher import OutputBatcher as OutputBatcher
from orchestrator.runners.usage import extract_metrics_and_usage
from orchestrator.runners.health_check import (
    DEFAULT_HEALTH_CHECK_COMMAND,
    HealthCheckCommandResult,
    format_health_check_failure,
    format_health_check_timeout,
    parse_health_check_command,
)

# Detection
from orchestrator.runners.agent_detector import (
    AGENT_CONFIG_FIELDS,
    ToolDetector,
    get_builtin_config_schema,
)
from orchestrator.runners.detection.config_utils import coerce_llm_config
from orchestrator.runners.detection.profile_resolution import resolve_model_for_profile

# Runtime sub-package
from orchestrator.runners.runtime import (
    ActionBudget,
    ActionBudgetConfig,
    AgentRunnerMonitor,
    FakeQuotaFetcher,
    HttpQuotaFetcher,
    NudgeAction,
    Nudger,
    NudgerConfig,
    QuotaFetcher,
    ReasoningDetectorConfig,
    ReasoningRepetitionDetector,
    RepetitionAction,
    RepetitionDetector,
    RepetitionDetectorConfig,
    TimeProvider,
)

if TYPE_CHECKING:
    from orchestrator.runners.executor import AgentRunnerExecutor, resolve_verifier_config
    from orchestrator.runners.agents.openhands.agent import OpenHandsAgent
    from orchestrator.runners.agents.openhands.docker_agent import (
        DockerOpenHandsAgent,
        build_docker_openhands_prompt,
        docker_openhands_recovery_tool_name,
    )
    from orchestrator.runners.agents.openhands.parser import OpenHandsEventParser


def __getattr__(name: str):  # type: ignore[misc]
    if name == "OpenHandsAgent":
        from orchestrator.runners.agents.openhands.agent import OpenHandsAgent  # noqa: PLC0415

        return OpenHandsAgent
    if name == "DockerOpenHandsAgent":
        from orchestrator.runners.agents.openhands.docker_agent import DockerOpenHandsAgent  # noqa: PLC0415

        return DockerOpenHandsAgent
    if name in {"build_docker_openhands_prompt", "docker_openhands_recovery_tool_name"}:
        import orchestrator.runners.agents.openhands.docker_agent as _oh_docker  # noqa: PLC0415

        return getattr(_oh_docker, name)
    if name == "AgentRunnerExecutor":
        from orchestrator.runners.executor import AgentRunnerExecutor  # noqa: PLC0415

        return AgentRunnerExecutor
    if name == "resolve_verifier_config":
        from orchestrator.runners.executor import resolve_verifier_config

        return resolve_verifier_config
    if name == "OpenHandsEventParser":
        from orchestrator.runners.agents.openhands.parser import OpenHandsEventParser

        return OpenHandsEventParser
    # Private names from openhands.agent used in tests
    if name == "_SDK_AVAILABLE":
        try:
            import orchestrator.runners.agents.openhands.agent as _oh_agent  # noqa: PLC0415

            return getattr(_oh_agent, "_SDK_AVAILABLE")  # pyright: ignore[reportPrivateUsage]
        except ImportError:
            return False
    if name == "_build_openhands_mcp_config":
        import orchestrator.runners.agents.openhands.agent as _oh_agent  # noqa: PLC0415

        return getattr(_oh_agent, "_build_openhands_mcp_config")  # pyright: ignore[reportPrivateUsage]
    if name == "_obs_get_req":
        import orchestrator.runners.agents.openhands.agent as _oh_agent  # noqa: PLC0415

        return getattr(_oh_agent, "_obs_get_req")  # pyright: ignore[reportPrivateUsage]
    # Private names from openhands.docker_agent used in tests
    if name == "_DOCKER_WORKSPACE_AVAILABLE":
        try:
            import orchestrator.runners.agents.openhands.docker_agent as _oh_docker  # noqa: PLC0415

            return getattr(_oh_docker, "_DOCKER_WORKSPACE_AVAILABLE")  # pyright: ignore[reportPrivateUsage]
        except ImportError:
            return False
    if name == "_detect_platform":
        import orchestrator.runners.agents.openhands.docker_agent as _oh_docker  # noqa: PLC0415

        return getattr(_oh_docker, "_detect_platform")  # pyright: ignore[reportPrivateUsage]
    # Private names from codex.common used in tests
    if name == "_CODEX_FALLBACK_MODELS":
        import orchestrator.runners.agents.codex.common as _codex_common  # noqa: PLC0415

        return getattr(_codex_common, "_CODEX_FALLBACK_MODELS")  # pyright: ignore[reportPrivateUsage]
    if name == "_sp":
        import orchestrator.runners.agents.codex.common as _codex_common  # noqa: PLC0415

        return getattr(_codex_common, "_sp")  # pyright: ignore[reportPrivateUsage]
    if name == "_build_workspace_write_config_toml":
        import orchestrator.runners.agents.codex.agent as _codex_agent  # noqa: PLC0415

        return getattr(_codex_agent, "_build_workspace_write_config_toml")  # pyright: ignore[reportPrivateUsage]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    # Core
    "AgentRunner",
    "SubmissionRepairExhaustedError",
    "SubmissionRejectedError",
    "AgentExecutionError",
    "AgentNotAvailableError",
    "AgentRateLimitError",
    "AgentTimeoutError",
    "AgentMetadataCallback",
    "AgentRunnerInfo",
    "BroadcastCallback",
    "ChecklistUpdateCallback",
    "EscalationCallback",
    "ExecutionContext",
    "SubmissionContract",
    "FailureDiagnostic",
    "FailureCategory",
    "FailureNextAction",
    "submission_rejection_requires_stop",
    "SubmissionAcknowledgement",
    "SubmissionRejectionCategory",
    "SubmissionRejectionEvidence",
    "SubmissionOutputContract",
    "SubmissionInvocation",
    "is_decision_submission",
    "is_advisory_submission",
    "submission_prompt_instruction",
    "submission_tool_input_schema",
    "validate_submission_arguments",
    "route_graph_tool_call",
    "ATTACH_CHECK_TOOL",
    "ATTACH_VERIFIER_TOOL",
    "CONSTRUCT_RELIABLE_PLAN_REGION_TOOL",
    "CREATE_CORRECTIVE_REGION_TOOL",
    "CREATE_DISCOVERY_REGION_TOOL",
    "CREATE_EFFECTFUL_BATCH_TOOL",
    "CREATE_GAP_PLANNER_TOOL",
    "REQUEST_GATE_TOOL",
    "RETIRE_OR_SUPERSEDE_TOOL",
    "SUBMIT_GRAPH_PATCH_TOOL",
    "SubmitGraphPatchToolSpec",
    "CREATE_PLAN_VERIFICATION_TOOL",
    "CREATE_SUCCESSOR_PLANNER_TOOL",
    "CREATE_WORK_REGION_TOOL",
    "GRADE_TOOL",
    "GraphCallbackToolSpec",
    "GraphToolSpec",
    "REQUEST_CLARIFICATION_TOOL",
    "ExecutionMetrics",
    "ExecutionResult",
    "GradeCallback",
    "GraphPatchCallback",
    "ClarificationCallback",
    "LogLineCallback",
    "RunnerRuntimeObservationCapability",
    "RunnerExecutionCloseCapability",
    "RunnerExecutionCloseDelivery",
    "RunnerExecutionCloseRequest",
    "RunnerExecutionClosure",
    "SubmitCallback",
    "SUBMIT_TOOL",
    "SubmissionToolSpec",
    "create_agent_runner",
    "get_registered_agent_runner_types",
    "get_graph_capable_agent_runner_types",
    "is_graph_capable_configuration",
    # Discovery
    "discover_agents",
    # Agent classes
    "CLIAgent",
    "ClaudeCliQuotaAgent",
    "is_owned_terminal_answer_stop",
    "create_cli_agent",
    "cli_config_for_command",
    "CodexServerAgent",
    "CodexCommandExecutionReceipt",
    "CodexDynamicToolReceipt",
    "build_codex_app_server_launch",
    "DockerOpenHandsAgent",
    "MockAgent",
    "MockBehavior",
    "OpenHandsAgent",
    "OpenHandsEventParser",
    "RealStdioTransport",
    # Parsers
    "ClaudeStreamParser",
    "CodexStreamParser",
    "RATE_LIMIT_PATTERN",
    "RATE_LIMIT_RESET_PATTERN",
    "parse_reset_time",
    "load_sub_agents",
    # OpenHands common
    "CallbackRegistry",
    "CompleteRecoveryExecutor",
    "DOCKER_OPENHANDS_RECOVERY_TOOL_NAME",
    "DEFAULT_OPENHANDS_TOOLS",
    "GetRequirementsExecutor",
    "OPENHANDS_TOOL_IMPORTS",
    "SetGradeExecutor",
    "SubmitExecutor",
    "UpdateChecklistExecutor",
    "ValidateRoutineExecutor",
    "build_openhands_prompt",
    "build_docker_openhands_prompt",
    "docker_openhands_recovery_tool_name",
    "build_openhands_execution_result",
    "extract_metrics",
    "register_builtin_tools",
    # Codex common
    "CODEX_SERVER_TOOL_ALLOWLIST",
    "JsonRpcTransport",
    "build_codex_server_prompt",
    "build_dynamic_tool_call_response",
    "build_dynamic_tool_specs",
    "build_execution_result",
    "build_jsonrpc_request",
    "enforce_tool_allowlist",
    "extract_agent_message_delta",
    "extract_codex_model_ids",
    "extract_dynamic_tool_call",
    "extract_item_activity_line",
    "extract_token_usage_update",
    "extract_tool_call_from_notification",
    "extract_turn_error",
    "extract_turn_finish_reasons",
    "extract_turn_usage",
    "fetch_codex_models",
    "is_allowed_tool",
    "normalize_codex_metrics",
    "normalize_codex_output_lines",
    "route_tool_call",
    "select_preferred_codex_model",
    "validate_codex_model_selection",
    # Scaffolding
    "ScaffoldingError",
    "ScaffoldingSpec",
    "copy_scaffolding",
    "ensure_gitignore",
    # Profiles
    "AgentConfigModel",
    "AgentNameConflictError",
    "AgentNoDefaultPromptError",
    "AgentNotFoundError",
    "AgentSchema",
    "AgentService",
    "CreateAgentRequest",
    "UpdateAgentRequest",
    "get_agent_system_prompt",
    "resolve_agent_name",
    "seed_default_agents",
    # Costs
    "ModelCostResolution",
    "calculate_model_usage_cost",
    "load_cost_table",
    "resolve_model_costs",
    # Execution
    "AgentRunnerExecutor",
    "resolve_verifier_config",
    "AttemptStore",
    "DEFAULT_HEALTH_CHECK_COMMAND",
    "EventBroadcaster",
    "HealthCheckCommandResult",
    "OutputBatcher",
    "PhaseHandler",
    "extract_metrics_and_usage",
    "format_health_check_failure",
    "format_health_check_timeout",
    "parse_health_check_command",
    # Detection
    "AGENT_CONFIG_FIELDS",
    "ToolDetector",
    "get_builtin_config_schema",
    "coerce_llm_config",
    "resolve_model_for_profile",
    # Runtime
    "ActionBudget",
    "ActionBudgetConfig",
    "AgentRunnerMonitor",
    "FakeQuotaFetcher",
    "HttpQuotaFetcher",
    "NudgeAction",
    "Nudger",
    "NudgerConfig",
    "QuotaFetcher",
    "ReasoningDetectorConfig",
    "ReasoningRepetitionDetector",
    "RepetitionAction",
    "RepetitionDetector",
    "RepetitionDetectorConfig",
    "TimeProvider",
]
