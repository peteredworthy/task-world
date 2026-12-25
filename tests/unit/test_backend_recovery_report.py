"""A completed status or a passing control cannot establish a release."""

import json
from pathlib import Path

import pytest

from scripts.backend_recovery.observe import OBSERVATIONS
from scripts.backend_recovery.report import (
    CASES,
    Identity,
    ProofError,
    begin_report,
    record_result,
    verify_release,
    verify_result,
    identity,
)


def test_release_requires_all_acceptance_cases_and_five_proofs(tmp_path: Path) -> None:
    report = begin_report(tmp_path)
    assert set(CASES) >= {
        f"{prefix}{i}"
        for prefix, n in {"L": 5, "D": 4, "C": 6, "G": 6, "R": 7}.items()
        for i in range(1, n + 1)
    } | {"general-runner", "feature-delivery", "correctness", "reliability", "architecture"}
    with pytest.raises(ProofError, match="T0"):
        verify_release(report)
    rows = json.loads(report.read_text())
    rows["cases"] = {"C2": rows["cases"]["C2"]}
    report.write_text(json.dumps(rows))
    with pytest.raises(ProofError, match="missing"):
        verify_release(report)


@pytest.fixture(scope="module")
def current() -> Identity:
    return identity()


def _passed_checks() -> list[dict[str, str]]:
    return [
        {"name": name, "expected": "passed", "observed": "passed", "run_id": "a" * 64}
        for name in OBSERVATIONS["C1"].tests
    ]


@pytest.mark.parametrize("corruption", ["stale", "missing", "skipped", "relabel", "tamper"])
def test_release_rejects_stale_or_misrepresented_evidence(
    tmp_path: Path, corruption: str, current: Identity
) -> None:
    report = begin_report(tmp_path, current=current)
    artifact = record_result(
        report,
        "C1",
        current=current,
        command=["uv", "run", "pytest", "fixture"],
        mode="scripted",
        evidence={
            "identity": current.model_dump(),
            "mode": "scripted",
            "checks": _passed_checks(),
        },
    )
    verify_result(report, "C1", current=current)
    rows = json.loads(report.read_text())
    if corruption == "stale":
        rows["cases"]["C1"]["revision"] = "0" * 64
    elif corruption == "missing":
        artifact.unlink()
    elif corruption == "skipped":
        rows["cases"]["C1"]["result"] = "skipped"
    elif corruption == "relabel":
        rows["cases"]["C1"]["mode"] = "real"
    else:
        artifact.write_text("{}")
    report.write_text(json.dumps(rows))
    with pytest.raises(ProofError):
        verify_result(report, "C1", current=current)


def test_completed_feature_without_its_required_receipt_cannot_pass(
    tmp_path: Path, current: Identity
) -> None:
    report = begin_report(tmp_path, current=current)
    record_result(
        report,
        "E2",
        current=current,
        command=["uv", "run", "python", "-m", "scripts.backend_recovery"],
        mode="scripted",
        evidence={"status": "completed", "passed": True},
    )
    with pytest.raises(ProofError, match="receipt"):
        verify_result(report, "E2", current=current)


def test_release_refuses_scripted_trials_even_under_a_real_case_label(
    tmp_path: Path, current: Identity
) -> None:
    report = begin_report(tmp_path, current=current)
    record_result(
        report,
        "E3",
        current=current,
        command=["test"],
        mode="real",
        evidence={"attempts": [{"mode": "scripted", "passed": True}] * 3},
    )
    with pytest.raises(ProofError, match="real"):
        verify_result(report, "E3", current=current)


def test_relabeling_an_old_observation_on_a_new_report_does_not_refresh_it(
    tmp_path: Path, current: Identity
) -> None:
    report = begin_report(tmp_path, current=current)
    checks = _passed_checks()
    for bad in (
        {
            "identity": {**current.model_dump(), "revision": "0" * 64},
            "mode": "scripted",
            "checks": checks,
        },
        {"identity": current.model_dump(), "mode": "scripted", "checks": ["NOT RUN"]},
        {"identity": current.model_dump(), "mode": "real", "checks": checks},
        {
            "identity": current.model_dump(),
            "mode": "scripted",
            "checks": [{**checks[0], "observed": "failed"}, *checks[1:]],
        },
    ):
        record_result(
            report, "C1", command=["test"], mode="scripted", evidence=bad, current=current
        )
        with pytest.raises(ProofError):
            verify_result(report, "C1", current=current)


def test_a_result_cannot_be_added_to_the_report_of_another_revision(
    tmp_path: Path, current: Identity
) -> None:
    report = begin_report(tmp_path, current=current)
    before = report.read_text()
    with pytest.raises(ProofError, match="stale"):
        record_result(
            report,
            "C1",
            command=["test"],
            mode="scripted",
            evidence={},
            current=current.model_copy(update={"revision": "0" * 64}),
        )
    assert report.read_text() == before


def test_case_requires_the_named_controls_and_foreground_captures(
    tmp_path: Path, current: Identity
) -> None:
    report = begin_report(tmp_path, current=current)
    facts = {"identity": current.model_dump(), "mode": "transport"}
    for case, evidence in (
        (
            "L5",
            {
                "checks": [
                    {
                        "name": "worker",
                        "run_id": "example",
                        "expected": "NOT RUN",
                        "observed": "NOT RUN",
                    }
                ]
            },
        ),
        ("E4", {"make test": "passed", "make test-codex-e2e": "passed"}),
    ):
        record_result(
            report,
            case,
            command=["test"],
            mode="transport",
            evidence={**facts, **evidence},
            current=current,
        )
        with pytest.raises(ProofError):
            verify_result(report, case, current=current)


def test_nested_product_verdict_and_real_transport_must_agree_with_the_trial(
    tmp_path: Path, current: Identity
) -> None:
    from scripts.backend_recovery.workspace import verified_inputs

    report = begin_report(tmp_path, current=current)
    names = verified_inputs().declared_tests
    tests = {
        "count": len(names),
        "passed": names,
        "exit": 0,
        "failed": {},
        "errors": [],
        "skipped": [],
    }
    receipt = {"commit": "a" * 40, "tree": "b" * 40, "branch": "orchestrator/run-fixture"}
    trial = {
        "run_id": "fixture",
        "mode": "scripted",
        "identity": current.model_dump(),
        "routine": "feature-delivery",
        "transport": {
            "mode": "scripted",
            "model": "loopback-scripted",
            "scripted": True,
            "turn_ids": ["same"],
        },
        "settings_sha256": "f" * 64,
        "status": "completed",
        "owners": [],
        "queued": [],
        "outstanding": [],
        "interventions": 0,
        "result": {"outstanding_count": 1, "content": {"verdict": "failed"}},
        "accepted": [],
        "decisions": [
            dict(
                before=[],
                after=[i],
                observation_ids=[i],
                reason="observed",
                scheduled={"key": str(i)},
            )
            for i in range(3)
        ],
        "finalization": receipt,
        "grade": {
            **receipt,
            "passed": True,
            "app_tests": tests,
            "protected": tests,
            "restart": {
                "passed": True,
                "pids": [11, 22],
                "checks": [
                    "created",
                    "durable_metadata",
                    "atomic_quota",
                    "move_copy_trash_retention_search",
                ],
            },
        },
    }
    record_result(report, "E1", command=["test"], mode="scripted", evidence=trial, current=current)
    with pytest.raises(ProofError):
        verify_result(report, "E1", current=current)
    attempts = [
        {
            **trial,
            "run_id": str(i),
            "mode": "real",
            "transport": {
                "mode": "real",
                "model": "loopback-scripted",
                "scripted": False,
                "turn_ids": ["same"],
            },
        }
        for i in range(3)
    ]
    record_result(
        report,
        "E3",
        command=["test"],
        mode="real",
        evidence={"attempts": attempts},
        current=current,
    )
    with pytest.raises(ProofError, match="real"):
        verify_result(report, "E3", current=current)


def test_general_runner_proof_requires_the_actual_child_receipts(
    tmp_path: Path, current: Identity
) -> None:
    report = begin_report(tmp_path, current=current)
    record_result(
        report,
        "general-runner",
        current=current,
        command=["test"],
        mode="scripted",
        evidence={
            "identity": current.model_dump(),
            "mode": "scripted",
            "checks": [
                {"name": key, "run_id": "b" * 64, "expected": "passed", "observed": "passed"}
                for key in ("D1", "D2")
            ],
        },
    )
    with pytest.raises(ProofError):
        verify_result(report, "general-runner", current=current)
