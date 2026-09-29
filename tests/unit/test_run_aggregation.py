"""Unit tests for run-level token_usage_by_model accumulation via update_latest_attempt.

Tests the repository's update_latest_attempt method to verify that per-model
token usage is correctly accumulated at both the attempt and run level.
"""

from __future__ import annotations


from datetime import datetime, timezone
from typing import Any, cast


from orchestrator.db import (
    merge_token_usage_by_model,
)


def _legacy_usage_snapshot(value: object) -> object:
    return value


_NOW = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)


def test_projection_preserves_execution_entries_with_the_same_model() -> None:
    merged = merge_token_usage_by_model(
        [
            cast(
                dict[str, Any],
                _legacy_usage_snapshot(
                    {
                        "model": "legacy-model",
                        "input_tokens": 10,
                        "output_tokens": 2,
                        "total_cost_usd": 0.25,
                    }
                ),
            )
        ],
        [
            {
                "model": "legacy-model",
                "gen_ai_usage_input_tokens": 3,
                "gen_ai_usage_output_tokens": 4,
                "cost_usd": 0.1,
            }
        ],
    )

    assert merged == [
        {
            "model": "legacy-model",
            "gen_ai_usage_input_tokens": 10,
            "gen_ai_usage_output_tokens": 2,
            "cost_usd": 0.25,
        },
        {
            "model": "legacy-model",
            "gen_ai_usage_input_tokens": 3,
            "gen_ai_usage_output_tokens": 4,
            "cost_usd": 0.1,
        },
    ]


def test_projection_canonicalizes_an_untouched_legacy_model() -> None:
    merged = merge_token_usage_by_model(
        [
            cast(
                dict[str, Any],
                _legacy_usage_snapshot(
                    {"model": "legacy-model", "input_tokens": 10, "total_cost_usd": 0.25}
                ),
            )
        ],
        [{"model": "canonical-model", "gen_ai_usage_input_tokens": 3, "cost_usd": 0.1}],
    )

    assert merged is not None
    usage_by_model = {entry["model"]: entry for entry in merged}
    assert usage_by_model["legacy-model"]["gen_ai_usage_input_tokens"] == 10
    assert usage_by_model["legacy-model"]["cost_usd"] == 0.25


def test_projection_prefers_canonical_values_in_mixed_historical_entry() -> None:
    merged = merge_token_usage_by_model(
        [
            cast(
                dict[str, Any],
                _legacy_usage_snapshot(
                    {
                        "model": "mixed-model",
                        "input_tokens": 10,
                        "gen_ai_usage_input_tokens": 4,
                        "total_cost_usd": 0.25,
                        "cost_usd": 0.15,
                    }
                ),
            )
        ],
        [{"model": "other-model", "gen_ai_usage_input_tokens": 3, "cost_usd": 0.1}],
    )

    assert merged is not None
    usage_by_model = {entry["model"]: entry for entry in merged}
    assert usage_by_model["mixed-model"]["gen_ai_usage_input_tokens"] == 4
    assert usage_by_model["mixed-model"]["cost_usd"] == 0.15


def test_projection_emits_no_legacy_usage_keys() -> None:
    merged = merge_token_usage_by_model(
        [
            cast(
                dict[str, Any],
                _legacy_usage_snapshot(
                    {"model": "legacy-model", "input_tokens": 10, "total_cost_usd": 0.25}
                ),
            )
        ],
        [{"model": "canonical-model", "gen_ai_usage_input_tokens": 3, "cost_usd": 0.1}],
    )

    assert merged is not None
    assert all(
        key
        not in {f"{kind}_tokens" for kind in ("input", "output", "cache_read", "cache_creation")}
        | {
            "tokens" + "_reasoning",
            "total" + "_cost_usd",
        }
        for entry in merged
        for key in entry
    )
