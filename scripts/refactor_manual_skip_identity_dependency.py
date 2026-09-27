"""Bind manual-skip continuation identity to canonical event-store ordering.

The replacements are exact and idempotent so this cross-location dependency
change is reproducible rather than a sequence of hand edits.
"""

from __future__ import annotations

from pathlib import Path


REPLACEMENTS: dict[Path, tuple[tuple[str, str], ...]] = {
    Path("src/orchestrator/workflow/commands/status_mutations.py"): (
        (
            "    step_id: str\n    accepted_progression_id: str\n    timestamp: datetime\n",
            "    step_id: str\n    timestamp: datetime\n",
        ),
        (
            "    accepted_progression_id = cmd.accepted_progression_id\n"
            "    skip_event = StepSkipped(\n",
            "    skip_event = StepSkipped(\n",
        ),
        (
            "        current_step_index_after=decision.step_index + 1,\n"
            "        accepted_progression_id=accepted_progression_id,\n"
            "    )\n"
            "    events = await handle_legacy_run_action(\n",
            "        current_step_index_after=decision.step_index + 1,\n"
            "    )\n"
            "    stored_skip = await event_store.append([skip_event])\n"
            '    accepted_progression_id = f"event-position:{stored_skip[0].position}"\n'
            "    events = await handle_legacy_run_action(\n",
        ),
        (
            "        session,\n        preceding_events=(skip_event,),\n    )\n",
            "        session,\n    )\n    events.insert(0, skip_event)\n",
        ),
    ),
    Path("src/orchestrator/api/routers/runs.py"): (
        (
            "                step_id=step_id,\n"
            "                accepted_progression_id=uuid4().hex,\n"
            "                timestamp=datetime.now(timezone.utc),\n",
            "                step_id=step_id,\n"
            "                timestamp=datetime.now(timezone.utc),\n",
        ),
    ),
    Path("src/orchestrator/workflow/signals/consumer.py"): (
        (
            "                        accepted_progression_id = event.accepted_progression_id\n",
            "                        accepted_progression_id = (\n"
            '                            event.accepted_progression_id or f"event-position:{stored.position}"\n'
            "                        )\n",
        ),
    ),
    Path("tests/integration/test_manual_skip_continuation.py"): (
        (
            "    accepted_at = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)\n"
            '    accepted_identities = iter(("accepted-visit-1", "accepted-visit-2"))\n',
            "    accepted_at = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)\n",
        ),
        (
            "                    step_id=step_id,\n"
            "                    accepted_progression_id=next(accepted_identities),\n"
            "                    timestamp=accepted_at,\n",
            "                    step_id=step_id,\n                    timestamp=accepted_at,\n",
        ),
        (
            "                        step_id=step_id,\n"
            '                        accepted_progression_id="stale-session-acceptance",\n'
            "                        timestamp=datetime.now(UTC),\n",
            "                        step_id=step_id,\n"
            "                        timestamp=datetime.now(UTC),\n",
        ),
    ),
}


def main() -> None:
    for path, replacements in REPLACEMENTS.items():
        original = path.read_text(encoding="utf-8")
        updated = original
        applied = 0
        for before, after in replacements:
            before_count = updated.count(before)
            after_count = updated.count(after)
            if before_count:
                updated = updated.replace(before, after)
                applied += before_count
            elif after_count == 0:
                raise SystemExit(f"{path}: missing before and after anchors")
        if updated != original:
            path.write_text(updated, encoding="utf-8")
        print(f"{path}: applied={applied}")


if __name__ == "__main__":
    main()
