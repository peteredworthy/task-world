"""Mechanically add durable manual-skip episode identity across four boundaries.

This script is intentionally narrow and idempotent.  Every replacement has an
exact before/after anchor; a file that contains neither form is rejected.  The
printed SHA-256 values and changed/unchanged disposition provide reproducible
match/hash/diff evidence for the cross-location refactor.
"""

from __future__ import annotations

import hashlib
from pathlib import Path


REPLACEMENTS: dict[Path, tuple[tuple[str, str], ...]] = {
    Path("src/orchestrator/workflow/events/types.py"): (
        (
            "    current_step_index_after: int | None = None\n\n\nclass StepHumanApprovalRecorded",
            "    current_step_index_after: int | None = None\n"
            "    # Exact accepted manual-skip episode. Historical/conditional skips omit it.\n"
            "    accepted_progression_id: str | None = None\n\n\n"
            "class StepHumanApprovalRecorded",
        ),
    ),
    Path("src/orchestrator/workflow/commands/status_mutations.py"): (
        (
            "import hashlib\nimport json\n",
            "import hashlib\n",
        ),
        (
            "    step.completed = True\n"
            "    skip_event = StepSkipped(\n"
            "        timestamp=cmd.timestamp,",
            "    step.completed = True\n"
            "    accepted_progression_id = hashlib.sha256(\n"
            "        (\n"
            '            f"manual-skip:{cmd.run_id}:{step.id}:{decision.step_index}:'
            '{cmd.timestamp.isoformat()}"\n'
            "        ).encode()\n"
            "    ).hexdigest()\n"
            "    skip_event = StepSkipped(\n"
            "        timestamp=cmd.timestamp,",
        ),
        (
            "        current_step_index_after=decision.step_index + 1,\n    )",
            "        current_step_index_after=decision.step_index + 1,\n"
            "        accepted_progression_id=accepted_progression_id,\n"
            "    )",
        ),
        (
            "    accepted_events = tuple(events)\n"
            "    accepted_progression_id = hashlib.sha256(\n"
            "        json.dumps(\n"
            '            [event.model_dump(mode="json") for event in accepted_events],\n'
            "            sort_keys=True,\n"
            '            separators=(",", ":"),\n'
            "        ).encode()\n"
            "    ).hexdigest()\n",
            "    accepted_events = tuple(events)\n",
        ),
    ),
    Path("src/orchestrator/workflow/legacy_policy.py"): (
        (
            "    skipped_step_accepted: bool\n    executable_runner: bool\n",
            "    skipped_step_accepted: bool\n"
            "    accepted_progression_id: str | None\n"
            "    executable_runner: bool\n",
        ),
        (
            "        or facts.current_step_index != identity.expected_current_step_index\n    ):",
            "        or facts.current_step_index != identity.expected_current_step_index\n"
            "        or facts.accepted_progression_id != identity.accepted_progression_id\n"
            "    ):",
        ),
    ),
    Path("src/orchestrator/workflow/signals/consumer.py"): (
        (
            "            def delivery_facts(run: Any) -> ManualSkipContinuationFacts:\n",
            "            async def delivery_facts(\n"
            "                run: Any, session: AsyncSession\n"
            "            ) -> ManualSkipContinuationFacts:\n"
            "                from orchestrator.db import SqliteEventStore\n"
            "                from orchestrator.workflow import StepSkipped, deserialize_event\n"
            "\n"
            "                accepted_progression_id: str | None = None\n"
            "                for stored in await SqliteEventStore(session).get_stream(run_id):\n"
            '                    if stored.event_type != "step_skipped":\n'
            "                        continue\n"
            "                    event = deserialize_event(stored.event_type, stored.payload)\n"
            "                    if (\n"
            "                        isinstance(event, StepSkipped)\n"
            "                        and event.step_id == identity.skipped_step_id\n"
            "                        and event.step_index == identity.skipped_step_index\n"
            '                        and event.skip_reason == "manual_skip"\n'
            "                    ):\n"
            "                        accepted_progression_id = event.accepted_progression_id\n",
        ),
        (
            "                    skipped_step_accepted=(\n"
            "                        indexed_step is not None\n"
            "                        and indexed_step.skipped\n"
            '                        and indexed_step.skip_reason == "manual_skip"\n'
            "                        and indexed_step.completed\n"
            "                    ),\n"
            "                    executable_runner=(",
            "                    skipped_step_accepted=(\n"
            "                        indexed_step is not None\n"
            "                        and indexed_step.skipped\n"
            '                        and indexed_step.skip_reason == "manual_skip"\n'
            "                        and indexed_step.completed\n"
            "                    ),\n"
            "                    accepted_progression_id=accepted_progression_id,\n"
            "                    executable_runner=(",
        ),
        (
            "            before = decide_manual_skip_continuation_delivery(delivery_facts(current_run), identity)\n",
            "            async with self._session_factory() as before_session:\n"
            "                before = decide_manual_skip_continuation_delivery(\n"
            "                    await delivery_facts(current_run, before_session), identity\n"
            "                )\n",
        ),
        (
            "            async with self._session_factory() as evidence_session:\n"
            "                evidence_service = await self._create_service(evidence_session)\n"
            "                current_run = await evidence_service.get_run(run_id)\n"
            "            after = decide_manual_skip_continuation_delivery(delivery_facts(current_run), identity)\n",
            "            async with self._session_factory() as evidence_session:\n"
            "                evidence_service = await self._create_service(evidence_session)\n"
            "                current_run = await evidence_service.get_run(run_id)\n"
            "                after = decide_manual_skip_continuation_delivery(\n"
            "                    await delivery_facts(current_run, evidence_session), identity\n"
            "                )\n",
        ),
    ),
}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def main() -> None:
    for path, replacements in REPLACEMENTS.items():
        original = path.read_text()
        updated = original
        matches = 0
        for before, after in replacements:
            before_count = updated.count(before)
            after_count = updated.count(after)
            if before_count == 1:
                updated = updated.replace(before, after)
                matches += 1
            elif before_count == 0 and after_count == 1:
                continue
            else:
                raise SystemExit(
                    f"{path}: ambiguous anchor before={before_count} after={after_count}"
                )
        disposition = "changed" if updated != original else "unchanged"
        if updated != original:
            path.write_text(updated)
        print(
            f"{path}: {disposition}; matches={matches}; "
            f"before={_digest(original)}; after={_digest(updated)}"
        )


if __name__ == "__main__":
    main()
