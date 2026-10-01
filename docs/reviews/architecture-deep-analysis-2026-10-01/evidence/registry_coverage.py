"""Enumerate event-model fields absent from projection retention.

Run from repository root with:
UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src uv run --no-sync --offline python docs/reviews/architecture-deep-analysis-2026-10-01/evidence/registry_coverage.py
"""

from __future__ import annotations

import json

from orchestrator.graph import EVENT_PAYLOAD_MODELS, EVENT_PAYLOAD_SPECS, payload_model_fields


def main() -> None:
    omitted: dict[str, list[str]] = {}
    required_omitted: dict[str, list[str]] = {}
    for event_type, model in EVENT_PAYLOAD_MODELS.items():
        spec = EVENT_PAYLOAD_SPECS[event_type]
        absent = payload_model_fields(model) - spec.projection
        if absent:
            omitted[event_type] = sorted(absent)
        required = {
            name
            for name, field in model.model_fields.items()
            if name != "root" and field.is_required()
        } - spec.projection
        if required:
            required_omitted[event_type] = sorted(required)

    print(
        json.dumps(
            {
                "measurement": "event-type/field occurrences; nested/root payload fields are expanded by payload_model_fields",
                "event_types_with_projection_omissions": len(omitted),
                "omitted_field_occurrences": sum(len(fields) for fields in omitted.values()),
                "required_top_level_fields_omitted": sum(
                    len(fields) for fields in required_omitted.values()
                ),
                "required_omissions_by_event_type": required_omitted,
                "omitted_fields_by_event_type": omitted,
            },
            sort_keys=True,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
