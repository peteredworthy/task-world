"""Exact candidate identity for final-acceptance check receipts."""

from collections.abc import Callable

from orchestrator.graph.models import CandidateRecord, CheckResultRecord


def final_audit_check_candidate_id(
    check: CheckResultRecord, record_for_id: Callable[[str], object | None]
) -> str | None:
    """Resolve a receipt's primary candidate only within its cited records."""
    cited = set(check.candidate_record_ids)
    if (
        check.value.candidate_record_ids
        and check.value.candidate_record_ids != check.candidate_record_ids
    ):
        return None
    explicit = check.candidate_record_id
    if explicit is not None:
        if explicit not in cited:
            return None
        candidate = record_for_id(explicit)
        if isinstance(candidate, CandidateRecord) and check.candidate_id in {
            candidate.record_id,
            candidate.candidate_id,
        }:
            return candidate.record_id
        return None
    matches = {
        candidate.record_id
        for record_id in cited
        if isinstance((candidate := record_for_id(record_id)), CandidateRecord)
        and check.candidate_id in {candidate.record_id, candidate.candidate_id}
    }
    return next(iter(matches)) if len(matches) == 1 else None
