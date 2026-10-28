"""Current graph execution usage accumulation on the run metadata projection."""

from typing import Any, cast


def merge_token_usage_into_run(
    run_model: Any,
    *,
    gen_ai_usage_input_tokens: int | None = None,
    gen_ai_usage_output_tokens: int | None = None,
    gen_ai_usage_cache_read_input_tokens: int | None = None,
    duration_ms: int | None = None,
    num_actions: int | None = None,
    token_usage_by_model: Any = None,
) -> None:
    """Append immutable execution usage and accumulate independent run timing facts.

    The graph dispatch path calls this through an injected usage callback.
    No-op when ``run_model`` is None.
    """
    if run_model is None:
        return
    if duration_ms is not None:
        run_model.total_duration_ms = (run_model.total_duration_ms or 0) + duration_ms
    if num_actions is not None:
        run_model.total_num_actions = (run_model.total_num_actions or 0) + num_actions

    if token_usage_by_model is not None and len(token_usage_by_model) > 0:
        existing = cast("list[dict[str, Any]]", run_model.token_usage_by_model or [])
        executions = [
            usage.model_dump(mode="json") if hasattr(usage, "model_dump") else dict(usage)
            for usage in token_usage_by_model
        ]
        run_model.token_usage_by_model = [*existing, *executions]
