"""Authoritative graph submission quality-gate contracts."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import threading
from time import perf_counter
from typing import Literal
from zipfile import ZipFile

import pytest
import uvloop
import yaml

from orchestrator.graph import build_projection, node_payload_view
from orchestrator.graph_runtime import (
    PROJECT_SUBMISSION_GATE_TIMEOUT_SECONDS,
    SUBMISSION_GATE_OUTPUT_BYTES,
    SubmissionGateCommand,
    SubmissionQualityGateError,
    bind_submission_gate_witness,
    capture_submission_gate_baseline,
    cleanup_read_only_execution_workspace,
    enforce_submission_quality_gate,
    gate_rejection_evidence,
    prepare_read_only_execution_workspace,
    resolve_submission_gate_commands,
    resolve_submission_gate_applicability,
    submission_gate_commands_from_baseline,
    submission_gate_failure_fingerprint,
)
from orchestrator.graph_runtime.errors import WorktreeSettlementError
from orchestrator.graph_runtime.submission_gate import _safe_gate_path
from tests.git_repositories import git, start_repo
from tests.unit.graph_test_utils import event


def _snapshot_identity(repo: Path) -> tuple[str, str]:
    start_repo(repo)
    git(["add", "-A"], cwd=repo)
    git(["commit", "--allow-empty", "-qm", "fixture"], cwd=repo)
    commit, tree = git(["rev-parse", "HEAD", "HEAD^{tree}"], cwd=repo).splitlines()
    return commit, tree


def test_uvloop_completed_gate_does_not_wait_for_its_supervisor(tmp_path: Path) -> None:
    """The server's uvloop transport sees EOF when the gate command exits."""
    commit, tree = _snapshot_identity(tmp_path)
    baseline = uvloop.run(
        capture_submission_gate_baseline(
            run_id="run-uvloop-completion",
            node_id="worker-uvloop-completion",
            execution_id="execution-uvloop-completion",
            lease_id="lease-uvloop-completion",
            lease_generation=1,
            base_snapshot_id="base-uvloop-completion",
            base_tree_sha=tree,
            node_payload={
                "acceptance_commands": ["printf gate-out; printf gate-err >&2"],
                "acceptance_command_timeout_seconds": 3,
            },
            dynamic_feature=None,
            worktree_path=tmp_path,
            snapshot_commit_sha=commit,
        )
    )

    assert baseline.results[0].status == "passed"
    assert baseline.results[0].stdout_tail == "gate-out"
    assert baseline.results[0].stderr_tail == "gate-err"


@pytest.mark.parametrize("mode", ("timeout", "cancel", "denied"))
def test_uvloop_gate_retains_ownership_until_cleanup(tmp_path: Path, mode: str) -> None:
    """Timeout, cancellation and denied signals still drain real gate processes."""
    commit, tree = _snapshot_identity(tmp_path)
    marker_path = tmp_path / "gate-ready"
    command = f"printf '%s %s\\n' $$ \"$HOME\" > {shlex.quote(str(marker_path))}; sleep 30"

    async def exercise() -> None:
        denial = asyncio.Event()
        allow_signal = mode != "denied"

        def signal_group(pgid: int, sig: int) -> None:
            if not allow_signal:
                denial.set()
                raise PermissionError(1, "Operation not permitted")
            os.killpg(pgid, sig)

        task = asyncio.create_task(
            capture_submission_gate_baseline(
                run_id=f"run-uvloop-{mode}",
                node_id="worker-uvloop-cleanup",
                execution_id="execution-uvloop-cleanup",
                lease_id="lease-uvloop-cleanup",
                lease_generation=1,
                base_snapshot_id="base-uvloop-cleanup",
                base_tree_sha=tree,
                node_payload={
                    "acceptance_commands": [command],
                    "acceptance_command_timeout_seconds": 30 if mode == "cancel" else 0.5,
                },
                dynamic_feature=None,
                worktree_path=tmp_path,
                snapshot_commit_sha=commit,
                process_group_signaler=signal_group,
            )
        )
        try:
            async with asyncio.timeout(10):
                while (marker := _complete_gate_ready_marker(marker_path)) is None:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
                pid, home = int(marker[0]), Path(marker[1])
                group = os.getpgid(pid)
                if mode == "cancel":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.shield(task)
                else:
                    if mode == "denied":
                        await denial.wait()
                        assert not task.done()
                        assert _gate_process_exists(pid)
                        assert home.exists()
                        allow_signal = True
                    baseline = await asyncio.shield(task)
                    assert baseline.results[0].status == "timeout"
                    if mode == "denied":
                        assert "Operation not permitted" in (
                            baseline.results[0].termination_warning or ""
                        )
                assert not _gate_process_group_exists(group)
                assert not home.exists()
        finally:
            allow_signal = True
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    uvloop.run(exercise())


def test_malformed_project_config_structure_fails_closed(tmp_path: Path) -> None:
    config_dir = tmp_path / ".task-world"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text("[]\n", encoding="utf-8")

    with pytest.raises(SubmissionQualityGateError, match="must contain a YAML object"):
        resolve_submission_gate_commands(
            node_payload={},
            dynamic_feature=None,
            worktree_path=tmp_path,
        )


def test_read_only_semantic_gate_policy_returns_before_malformed_project_config(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / ".task-world"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text("not: [valid", encoding="utf-8")
    node = {
        "kind": "worker",
        "access_mode": "read_only",
        "semantic_stage": "discovery",
        "effect_contract": "read_only_semantic",
        "acceptance_commands": ["exit 99"],
    }

    applicability = resolve_submission_gate_applicability(node)
    commands = resolve_submission_gate_commands(
        node_payload=node,
        dynamic_feature={"acceptance_command": "exit 98"},
        worktree_path=tmp_path,
    )

    assert applicability.execute_commands is False
    assert applicability.legacy_normalized is False
    assert commands == ()


@pytest.mark.asyncio
async def test_read_only_semantic_baseline_and_report_persist_empty_contract(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / ".task-world"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text("not: [valid", encoding="utf-8")
    node = {
        "kind": "worker",
        "access_mode": "read_only",
        "semantic_stage": "discovery",
        "effect_contract": "read_only_semantic",
    }
    authority = {
        "run_id": "run-read-only",
        "node_id": "worker-discovery",
        "execution_id": "exec-discovery",
        "lease_id": "lease-discovery",
        "lease_generation": 1,
        "base_snapshot_id": "baseline-discovery",
        "base_tree_sha": "a" * 40,
    }
    baseline = await capture_submission_gate_baseline(
        **authority,
        node_payload=node,
        dynamic_feature={"acceptance_command": "exit 98"},
        worktree_path=tmp_path,
    )
    report = await enforce_submission_quality_gate(
        **authority,
        node_payload=node,
        dynamic_feature={"acceptance_command": "exit 98"},
        worktree_path=tmp_path,
        baseline=baseline,
    )

    assert baseline.status == "no_configured_commands"
    assert baseline.results == ()
    assert report.status == "no_configured_commands"
    assert report.results == ()


def test_legacy_live_discovery_contract_normalizes_narrowly() -> None:
    projection = build_projection(
        [
            event(
                "node_created",
                {
                    "node_id": "worker-discovery-retry-1",
                    "kind": "worker",
                    "role": "discovery",
                    "state": "ready",
                    "access_mode": "read_only",
                    "semantic_stage": "discovery",
                },
                position=215,
            )
        ]
    )
    replayed = node_payload_view(projection, "worker-discovery-retry-1")
    assert replayed is not None
    applicability = resolve_submission_gate_applicability(replayed)

    assert applicability.effect_contract == "read_only_semantic"
    assert applicability.execute_commands is False
    assert applicability.legacy_normalized is True


def test_legacy_normalization_rejects_ambiguous_worker_contract() -> None:
    with pytest.raises(SubmissionQualityGateError, match="effect_contract is missing"):
        resolve_submission_gate_applicability(
            {
                "kind": "worker",
                "access_mode": "read_only",
                "semantic_stage": "corrective_work",
            }
        )


@pytest.mark.parametrize(
    "node",
    [
        {"kind": "worker", "access_mode": "write"},
        {
            "kind": "worker",
            "access_mode": "write",
            "semantic_stage": "discovery",
            "effect_contract": "effectful_write",
        },
        {
            "kind": "worker",
            "access_mode": "read_only",
            "semantic_stage": "discovery",
            "effect_contract": "effectful_write",
        },
    ],
)
def test_gate_policy_fails_closed_for_missing_or_inconsistent_effect_contract(
    node: dict[str, object],
) -> None:
    with pytest.raises(
        SubmissionQualityGateError,
        match="effect contract|effect_contract|effectful_write",
    ):
        resolve_submission_gate_applicability(node)


def test_source_specific_timeouts_are_validated_and_project_default_is_long(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / ".task-world"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text('test_command: "printf project"\n')
    node = {
        "kind": "worker",
        "access_mode": "write",
        "effect_contract": "effectful_write",
        "acceptance_commands": ["printf node"],
        "acceptance_command_timeout_seconds": 17,
    }
    commands = resolve_submission_gate_commands(
        node_payload=node,
        dynamic_feature={
            "acceptance_command": "printf dynamic",
            "acceptance_command_timeout_seconds": 29,
        },
        worktree_path=tmp_path,
    )
    assert [command.timeout_seconds for command in commands] == [
        17,
        29,
        PROJECT_SUBMISSION_GATE_TIMEOUT_SECONDS,
    ]

    for invalid in (True, 0, 3601, "725"):
        with pytest.raises(SubmissionQualityGateError, match="timeout"):
            resolve_submission_gate_commands(
                node_payload={**node, "acceptance_command_timeout_seconds": invalid},
                dynamic_feature=None,
                worktree_path=tmp_path,
            )


def test_duplicate_host_validation_retains_project_authority(tmp_path: Path) -> None:
    config_dir = tmp_path / ".task-world"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        'test_command: "printf host"\nhost_validation_command: "printf host"\n',
    )
    (command,) = resolve_submission_gate_commands(
        node_payload={"acceptance_commands": ["printf host"]},
        dynamic_feature=None,
        worktree_path=tmp_path,
    )
    assert (command.command, command.source) == (
        "printf host",
        "project_host_validation_command",
    )


@pytest.mark.parametrize("semantic_stage", ["effectful_batch", "corrective_work"])
def test_reliable_plan_intermediate_workers_defer_dynamic_acceptance_to_final_audit(
    tmp_path: Path,
    semantic_stage: str,
) -> None:
    config_dir = tmp_path / ".task-world"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text('test_command: "printf project"\n')
    node = {
        "kind": "worker",
        "access_mode": "write",
        "effect_contract": "effectful_write",
        "semantic_stage": semantic_stage,
        "acceptance_commands": ["printf batch"],
    }

    commands = resolve_submission_gate_commands(
        node_payload=node,
        dynamic_feature={"acceptance_command": "exit 97"},
        worktree_path=tmp_path,
    )

    assert [(command.command, command.source) for command in commands] == [
        ("printf batch", "node_acceptance_commands"),
        ("printf project", "project_test_command"),
    ]


@pytest.mark.asyncio
async def test_read_only_execution_workspace_is_exact_disposable_and_isolated(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)
    (repo / "tracked.txt").write_text("leased\n", encoding="utf-8")

    workspace = await prepare_read_only_execution_workspace(
        source_worktree=repo,
        snapshot_commit_sha=commit,
        snapshot_tree_sha=tree,
    )
    root = workspace.root
    try:
        assert (workspace.checkout / "tracked.txt").read_text(encoding="utf-8") == "baseline\n"
        (workspace.checkout / "tracked.txt").write_text("runner-dirty\n", encoding="utf-8")
        (workspace.checkout / "ignored-residue").write_text("residue\n", encoding="utf-8")
        assert (repo / "tracked.txt").read_text(encoding="utf-8") == "leased\n"
        assert (repo / "ignored-residue").exists() is False
    finally:
        await cleanup_read_only_execution_workspace(
            source_worktree=repo,
            workspace=workspace,
        )
    assert root.exists() is False


def test_gate_resolution_uses_contract_sources_and_deduplicates(tmp_path: Path) -> None:
    config_dir = tmp_path / ".task-world"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        'test_command: "printf project"\ntest_command_timeout_seconds: 23\n',
        encoding="utf-8",
    )

    commands = resolve_submission_gate_commands(
        node_payload={
            "acceptance_commands": ["printf node", "printf shared"],
            "acceptance_command_timeout_seconds": 7,
            # Agent-authored prose is deliberately not a baseline exemption.
            "baseline_failures": ["all failures are unrelated"],
        },
        dynamic_feature={
            "acceptance_command": "printf shared",
            "acceptance_command_timeout_seconds": 11,
        },
        worktree_path=tmp_path,
    )

    assert [(command.command, command.source) for command in commands] == [
        ("printf node", "node_acceptance_commands"),
        ("printf shared", "node_acceptance_commands"),
        ("printf project", "project_test_command"),
    ]
    assert [command.timeout_seconds for command in commands] == [7, 7, 23]


@pytest.mark.asyncio
async def test_no_configured_commands_is_explicit_and_does_not_invent_default(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / ".task-world"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text('test_command: ""\n', encoding="utf-8")
    commit, tree = _snapshot_identity(tmp_path)
    report = await enforce_submission_quality_gate(
        run_id="run-1",
        node_id="worker-1",
        execution_id="exec-1",
        lease_id="lease-1",
        lease_generation=2,
        base_snapshot_id="base-1",
        base_tree_sha=tree,
        node_payload={},
        dynamic_feature={"acceptance_command": ""},
        worktree_path=tmp_path,
        candidate_tree_sha=tree,
        snapshot_commit_sha=commit,
    )

    assert report.status == "no_configured_commands"
    assert report.results == ()


@pytest.mark.asyncio
async def test_failure_is_actionable_and_stops_before_later_command(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-run"
    commit, tree = _snapshot_identity(tmp_path)
    with pytest.raises(SubmissionQualityGateError) as caught:
        await enforce_submission_quality_gate(
            run_id="run-1",
            node_id="worker-1",
            execution_id="exec-1",
            lease_id="lease-1",
            lease_generation=1,
            base_snapshot_id="base-1",
            base_tree_sha=tree,
            node_payload={
                "acceptance_commands": [
                    "printf 'specific failure' >&2; exit 7",
                    f"touch {marker}",
                ]
            },
            dynamic_feature=None,
            worktree_path=tmp_path,
            candidate_tree_sha=tree,
            snapshot_commit_sha=commit,
        )

    assert "exit code 7" in str(caught.value)
    assert "specific failure" in str(caught.value)
    assert "submit again in this session" in str(caught.value)
    assert marker.exists() is False
    assert caught.value.report is not None
    assert caught.value.report.status == "failed"
    assert caught.value.report.exit_code == 7


@pytest.mark.asyncio
async def test_output_is_streamed_to_bounded_tail_with_complete_hash(tmp_path: Path) -> None:
    output_bytes = SUBMISSION_GATE_OUTPUT_BYTES + 4096
    commit, tree = _snapshot_identity(tmp_path)
    report = await enforce_submission_quality_gate(
        run_id="run-1",
        node_id="worker-1",
        execution_id="exec-1",
        lease_id="lease-1",
        lease_generation=1,
        base_snapshot_id="base-1",
        base_tree_sha=tree,
        node_payload={"acceptance_commands": [f"head -c {output_bytes} /dev/zero"]},
        dynamic_feature=None,
        worktree_path=tmp_path,
        candidate_tree_sha=tree,
        snapshot_commit_sha=commit,
    )

    (result,) = report.results
    assert result.status == "passed"
    assert result.stdout_bytes == output_bytes
    assert result.stdout_truncated is True
    assert len(result.stdout_tail.encode("utf-8")) == SUBMISSION_GATE_OUTPUT_BYTES
    assert result.stdout_sha256 == hashlib.sha256(bytes(output_bytes)).hexdigest()


@pytest.mark.asyncio
async def test_timeout_is_bounded_and_reported(tmp_path: Path) -> None:
    commit, tree = _snapshot_identity(tmp_path)
    with pytest.raises(SubmissionQualityGateError) as caught:
        await enforce_submission_quality_gate(
            run_id="run-1",
            node_id="worker-1",
            execution_id="exec-1",
            lease_id="lease-1",
            lease_generation=1,
            base_snapshot_id="base-1",
            base_tree_sha=tree,
            node_payload={
                "acceptance_commands": ["sleep 5"],
                "acceptance_command_timeout_seconds": 0.05,
            },
            dynamic_feature=None,
            worktree_path=tmp_path,
            candidate_tree_sha=tree,
            snapshot_commit_sha=commit,
        )

    assert "timed out" in str(caught.value)
    assert caught.value.report is not None
    assert caught.value.report.status == "timeout"
    assert caught.value.report.exit_code is None


@pytest.mark.asyncio
async def test_matching_timeout_is_never_baseline_exempted(tmp_path: Path) -> None:
    commit, tree = _snapshot_identity(tmp_path)
    authority = {
        "run_id": "run-timeout",
        "node_id": "worker-timeout",
        "execution_id": "exec-timeout",
        "lease_id": "lease-timeout",
        "lease_generation": 1,
        "base_snapshot_id": "base-timeout",
        "base_tree_sha": tree,
    }
    node_payload = {
        "acceptance_commands": ["sleep 5"],
        "acceptance_command_timeout_seconds": 0.05,
    }
    baseline = await capture_submission_gate_baseline(
        **authority,
        node_payload=node_payload,
        dynamic_feature=None,
        worktree_path=tmp_path,
        snapshot_commit_sha=commit,
    )

    with pytest.raises(SubmissionQualityGateError) as caught:
        await enforce_submission_quality_gate(
            **authority,
            node_payload={
                **node_payload,
                "accepted_baseline_failure_fingerprints": list(baseline.failure_fingerprints),
            },
            dynamic_feature=None,
            worktree_path=tmp_path,
            baseline=baseline,
            candidate_tree_sha=tree,
            snapshot_commit_sha=commit,
        )

    assert baseline.results[0].status == "timeout"
    assert caught.value.report is not None
    assert caught.value.report.status == "timeout"


@pytest.mark.asyncio
async def test_passed_report_binds_exact_staged_boundary_identity(tmp_path: Path) -> None:
    commit, tree = _snapshot_identity(tmp_path)
    report = await enforce_submission_quality_gate(
        run_id="run-1",
        node_id="worker-1",
        execution_id="exec-1",
        lease_id="lease-1",
        lease_generation=3,
        base_snapshot_id="base-1",
        base_tree_sha=tree,
        node_payload={"acceptance_commands": ["printf passed"]},
        dynamic_feature=None,
        worktree_path=tmp_path,
        candidate_tree_sha=tree,
        snapshot_commit_sha=commit,
    )
    witness = bind_submission_gate_witness(
        report,
        snapshot_id="snapshot-1",
        snapshot_ref="refs/orchestrator/snapshots/snapshot-1",
        commit_sha="a" * 40,
        tree_sha="b" * 40,
        boundary_hash="sha256:" + "c" * 64,
        durable_audit_reference="graph-event:run-1:1",
    )

    assert witness.disposition == "passed"
    assert witness.run_id == "run-1"
    assert witness.node_id == "worker-1"
    assert witness.execution_id == "exec-1"
    assert witness.lease_id == "lease-1"
    assert witness.lease_generation == 3
    assert witness.base_snapshot_id == "base-1"
    assert witness.validated_boundary.tree_sha == "b" * 40
    assert witness.validated_boundary.boundary_hash == "sha256:" + "c" * 64
    assert witness.commands[0].command_sha256 == hashlib.sha256(b"printf passed").hexdigest()


@pytest.mark.asyncio
async def test_unchanged_base_tree_failure_is_explicitly_exempted(tmp_path: Path) -> None:
    commit, tree = _snapshot_identity(tmp_path)
    authority = {
        "run_id": "run-1",
        "node_id": "worker-1",
        "execution_id": "exec-1",
        "lease_id": "lease-1",
        "lease_generation": 4,
        "base_snapshot_id": "base-1",
        "base_tree_sha": tree,
    }
    node_payload = {
        "acceptance_commands": [
            "printf 'FAILED tests/unit/test_known.py::test_red - AssertionError\\n' >&2; exit 8"
        ]
    }
    baseline = await capture_submission_gate_baseline(
        **authority,
        node_payload=node_payload,
        dynamic_feature=None,
        worktree_path=tmp_path,
        snapshot_commit_sha=commit,
    )

    report = await enforce_submission_quality_gate(
        **authority,
        node_payload={
            **node_payload,
            "accepted_baseline_failure_fingerprints": list(baseline.failure_fingerprints),
        },
        dynamic_feature=None,
        worktree_path=tmp_path,
        baseline=baseline,
        candidate_tree_sha=tree,
        snapshot_commit_sha=commit,
    )

    assert baseline.status == "failed"
    assert len(baseline.failure_fingerprints) == 1
    assert report.status == "baseline_exempted"
    assert report.baseline_failure_fingerprints == baseline.failure_fingerprints


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_project_gate_reports_the_reason_for_a_failed_test(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    unit_tests = repo / "tests" / "unit"
    unit_tests.mkdir(parents=True)
    integration_tests = repo / "tests" / "integration"
    integration_tests.mkdir()
    (integration_tests / "test_smoke.py").write_text(
        "def test_smoke():\n    pass\n", encoding="utf-8"
    )
    (unit_tests / "test_diagnostic.py").write_text(
        'def test_reports_reason():\n    assert False, "distinctive gate diagnostic"\n',
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[2]
    command = yaml.safe_load((root / ".task-world" / "config.yaml").read_text(encoding="utf-8"))[
        "test_command"
    ]
    assert command.startswith("uv run pytest ")
    # Use the installed test interpreter without resolving dependencies in this
    # disposable repository; retain the project's pytest options and scope. Reuse
    # the installed bytecode, because a gate starts with an empty cache of its own.
    test_command = (
        "env -u PYTHONPYCACHEPREFIX PYTHONDONTWRITEBYTECODE=1 "
        + command.replace("uv run pytest ", f"{shlex.quote(sys.executable)} -m pytest ", 1)
        + " -n 0"
    )
    config_path = repo / ".task-world" / "config.yaml"
    config_path.parent.mkdir()
    config_path.write_text(yaml.safe_dump({"test_command": test_command}), encoding="utf-8")
    commit, tree = _snapshot_identity(repo)

    baseline = await capture_submission_gate_baseline(
        run_id="diagnostic-run",
        node_id="diagnostic-node",
        execution_id="diagnostic-execution",
        lease_id="diagnostic-lease",
        lease_generation=1,
        base_snapshot_id="diagnostic-snapshot",
        base_tree_sha=tree,
        node_payload={},
        dynamic_feature=None,
        worktree_path=repo,
        snapshot_commit_sha=commit,
    )

    result = baseline.results[0]
    assert baseline.status == "failed"
    assert result.failed_test_ids == ("tests/unit/test_diagnostic.py::test_reports_reason",)
    assert "distinctive gate diagnostic" in result.stdout_tail


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["project_test_command", "project_host_validation_command"])
async def test_unchanged_project_failure_is_typed_as_environment_blockage(
    tmp_path: Path,
    source: Literal["project_test_command", "project_host_validation_command"],
) -> None:
    commit, tree = _snapshot_identity(tmp_path)
    authority = {
        "run_id": "run-project-blocked",
        "node_id": "worker-project-blocked",
        "execution_id": "exec-project-blocked",
        "lease_id": "lease-project-blocked",
        "lease_generation": 1,
        "base_snapshot_id": "base-project-blocked",
        "base_tree_sha": tree,
    }
    commands = (
        SubmissionGateCommand(
            command=(
                "printf 'FAILED tests/integration/test_env.py::test_service - unavailable\\n' "
                ">&2; exit 1"
            ),
            source=source,
        ),
    )
    baseline = await capture_submission_gate_baseline(
        **authority,
        node_payload={},
        dynamic_feature=None,
        worktree_path=tmp_path,
        snapshot_commit_sha=commit,
        resolved_commands=commands,
    )
    # A dedicated host validation cannot be waived by a matching fingerprint.
    node_payload = (
        {"accepted_baseline_failure_fingerprints": list(baseline.failure_fingerprints)}
        if source == "project_host_validation_command"
        else {}
    )
    assert baseline.failure_fingerprints

    with pytest.raises(SubmissionQualityGateError) as caught:
        await enforce_submission_quality_gate(
            **authority,
            node_payload=node_payload,
            dynamic_feature=None,
            worktree_path=tmp_path,
            baseline=baseline,
            candidate_tree_sha=tree,
            snapshot_commit_sha=commit,
            resolved_commands=commands,
        )

    result = caught.value.report
    assert result is not None
    assert result.failure_category == "validation_environment_blockage"
    assert result.failed_test_ids == ("tests/integration/test_env.py::test_service",)


@pytest.mark.asyncio
async def test_changed_failure_fingerprint_is_not_exempted(tmp_path: Path) -> None:
    commit, tree = _snapshot_identity(tmp_path)
    authority = {
        "run_id": "run-1",
        "node_id": "worker-1",
        "execution_id": "exec-1",
        "lease_id": "lease-1",
        "lease_generation": 4,
        "base_snapshot_id": "base-1",
        "base_tree_sha": tree,
    }
    baseline = await capture_submission_gate_baseline(
        **authority,
        node_payload={
            "acceptance_commands": [
                "printf 'FAILED tests/unit/test_before.py::test_red - before\\n' >&2; exit 8"
            ]
        },
        dynamic_feature=None,
        worktree_path=tmp_path,
        snapshot_commit_sha=commit,
    )

    with pytest.raises(SubmissionQualityGateError, match="exit code 8"):
        await enforce_submission_quality_gate(
            **authority,
            node_payload={
                "acceptance_commands": [
                    "printf 'FAILED tests/unit/test_after.py::test_red - after\\n' >&2; exit 8"
                ]
            },
            dynamic_feature=None,
            worktree_path=tmp_path,
            baseline=baseline,
            candidate_tree_sha=tree,
            snapshot_commit_sha=commit,
        )


@pytest.mark.asyncio
async def test_semantic_failure_identity_ignores_incidental_pytest_output(tmp_path: Path) -> None:
    commit, tree = _snapshot_identity(tmp_path)
    authority = {
        "run_id": "run-semantic",
        "node_id": "worker-semantic",
        "execution_id": "exec-semantic",
        "lease_id": "lease-semantic",
        "lease_generation": 1,
        "base_snapshot_id": "base-semantic",
        "base_tree_sha": tree,
    }
    baseline = await capture_submission_gate_baseline(
        **authority,
        node_payload={
            "acceptance_commands": [
                "printf '/tmp/pytest-1 .F 1.02s\\n"
                "FAILED tests/unit/test_same.py::test_red - first details\\n' >&2; exit 1"
            ]
        },
        dynamic_feature=None,
        worktree_path=tmp_path,
        snapshot_commit_sha=commit,
    )
    command = baseline.results[0].command
    candidate = await capture_submission_gate_baseline(
        **authority,
        node_payload={
            "acceptance_commands": [
                command.replace(
                    "/tmp/pytest-1 .F 1.02s", "/tmp/pytest-99 12 passed .F 8.77s"
                ).replace("first details", "different assertion rendering")
            ]
        },
        dynamic_feature=None,
        worktree_path=tmp_path,
        snapshot_commit_sha=commit,
    )

    assert baseline.results[0].stderr_sha256 != candidate.results[0].stderr_sha256
    # Command identity remains an integrity/authority input, so compare parsed
    # semantic evidence using otherwise identical command contracts.
    adjusted = candidate.results[0].model_copy(
        update={
            "command": baseline.results[0].command,
            "command_sha256": baseline.results[0].command_sha256,
        }
    )
    assert submission_gate_failure_fingerprint(baseline.results[0]) == (
        submission_gate_failure_fingerprint(adjusted)
    )


@pytest.mark.asyncio
async def test_added_failure_changes_semantic_identity_and_missing_test_is_candidate(
    tmp_path: Path,
) -> None:
    commit, tree = _snapshot_identity(tmp_path)
    common = {
        "run_id": "run-added",
        "node_id": "worker-added",
        "execution_id": "exec-added",
        "lease_id": "lease-added",
        "lease_generation": 1,
        "base_snapshot_id": "base-added",
        "base_tree_sha": tree,
        "dynamic_feature": None,
        "worktree_path": tmp_path,
        "snapshot_commit_sha": commit,
    }
    one = await capture_submission_gate_baseline(
        **common,
        node_payload={
            "acceptance_commands": ["printf 'FAILED tests/a.py::test_one - red\\n' >&2; exit 1"]
        },
    )
    two = one.results[0].model_copy(
        update={
            "failed_test_ids": ("tests/a.py::test_one", "tests/b.py::test_two"),
            "failed_test_evidence": (
                "FAILED:tests/a.py::test_one",
                "FAILED:tests/b.py::test_two",
            ),
        }
    )
    missing = await capture_submission_gate_baseline(
        **common,
        node_payload={
            "acceptance_commands": [
                "printf 'ERROR: file or directory not found: tests/new_feature.py\\n' >&2; exit 4"
            ]
        },
    )
    assert submission_gate_failure_fingerprint(one.results[0]) != (
        submission_gate_failure_fingerprint(two)
    )
    assert missing.results[0].failure_category == "candidate_check_failure"
    assert missing.results[0].failed_test_ids == ("tests/new_feature.py",)
    assert missing.failure_fingerprints


@pytest.mark.asyncio
async def test_rejection_evidence_keeps_late_summary_and_integrity_hashes(tmp_path: Path) -> None:
    commit, tree = _snapshot_identity(tmp_path)
    with pytest.raises(SubmissionQualityGateError) as caught:
        await enforce_submission_quality_gate(
            run_id="run-feedback",
            node_id="worker-feedback",
            execution_id="exec-feedback",
            lease_id="lease-feedback",
            lease_generation=1,
            base_snapshot_id="base-feedback",
            base_tree_sha=tree,
            node_payload={
                "acceptance_commands": [
                    "head -c 6000 /dev/zero | tr '\\0' .; "
                    "printf '\\nFAILED tests/unit/test_late.py::test_summary - useful diagnostic\\n' "
                    ">&2; exit 1"
                ]
            },
            dynamic_feature=None,
            worktree_path=tmp_path,
            candidate_tree_sha=tree,
            snapshot_commit_sha=commit,
        )

    assert caught.value.report is not None
    evidence = gate_rejection_evidence(caught.value.report)
    assert evidence.category == "candidate_check_failure"
    assert evidence.exit_code == 1
    assert evidence.failed_test_ids == ("tests/unit/test_late.py::test_summary",)
    assert "useful diagnostic" in evidence.final_diagnostic
    assert evidence.stdout_sha256
    assert evidence.stderr_sha256
    assert evidence.semantic_failure_fingerprint
    assert evidence.durable_audit_reference is None


@pytest.mark.asyncio
async def test_gate_uses_exact_snapshot_and_sanitized_disposable_environment(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "version.txt").write_text("committed\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)
    (repo / "version.txt").write_text("leased-worktree\n", encoding="utf-8")
    hostile_journal = repo / "tmp" / ".orchestrator" / "state" / "history.jsonl"
    command = (
        'test "$(cat version.txt)" = committed && '
        'test "$FEATURE_GATE_VALUE" = required-value && '
        'test -z "${GIT_DIR:-}" && '
        'test -z "${ORCHESTRATOR_EVENT_JOURNAL_PATH:-}" && '
        "touch gate-created && "
        'printf \'%s\\n\' "$HOME" "$TMPDIR" "$UV_CACHE_DIR" '
        '"$XDG_STATE_HOME" "$VIRTUAL_ENV"'
    )
    report = await enforce_submission_quality_gate(
        run_id="run-hermetic",
        node_id="worker-hermetic",
        execution_id="exec-hermetic",
        lease_id="lease-hermetic",
        lease_generation=1,
        base_snapshot_id="base-hermetic",
        base_tree_sha=tree,
        node_payload={"acceptance_commands": [command]},
        dynamic_feature=None,
        worktree_path=repo,
        candidate_tree_sha=tree,
        snapshot_commit_sha=commit,
        host_environment={
            "PATH": os.environ["PATH"],
            "HOME": str(repo),
            "FEATURE_GATE_VALUE": "required-value",
            "GIT_DIR": str(repo / ".git"),
            "PYTEST_ADDOPTS": "--must-not-leak",
            "ORCHESTRATOR_EVENT_JOURNAL_PATH": str(hostile_journal),
        },
    )

    assert report.status == "passed"
    paths = [Path(value) for value in report.results[0].stdout_tail.splitlines()]
    assert len(paths) == 5
    runtime_root = paths[0].parent
    assert all(path.is_relative_to(runtime_root) for path in paths)
    assert all(not path.exists() for path in paths)
    assert (repo / "gate-created").exists() is False
    assert hostile_journal.exists() is False
    assert (repo / "version.txt").read_text(encoding="utf-8") == "leased-worktree\n"


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_gate_reuses_python_bytecode_only_within_its_disposable_workspace(
    tmp_path: Path,
) -> None:
    uv_executable = shutil.which("uv")
    assert uv_executable is not None
    probe_command = f"{shlex.quote(uv_executable)} run --no-project python check_gate_cache.py"
    repo = tmp_path / "repo"
    repo.mkdir()
    module = repo / "gate_cache_probe.py"
    module.write_text('VALUE = "committed"\n', encoding="utf-8")
    (repo / "check_gate_cache.py").write_text(
        """\
from importlib.util import cache_from_source
from pathlib import Path
import pathlib
import sys

prefix = Path(sys.pycache_prefix)
source = Path("gate_cache_probe.py").resolve()
bytecode = Path(cache_from_source(str(source)))
reuse = sys.argv[1] == "reuse"
assert prefix == Path.home().parent / "cache" / "pycache"
assert Path(pathlib.__cached__).is_relative_to(prefix)
assert bytecode.is_relative_to(prefix)
assert bytecode.exists() == reuse, f"Unexpected bytecode cache state: {bytecode}"
previous_mtime = bytecode.stat().st_mtime_ns if reuse else None

import gate_cache_probe

assert gate_cache_probe.VALUE == "committed"
assert bytecode.is_file(), f"Python did not write private bytecode: {bytecode}"
if reuse:
    assert bytecode.stat().st_mtime_ns == previous_mtime
assert not (source.parent / "__pycache__").exists()
print(bytecode)
""",
        encoding="utf-8",
    )
    commit, tree = _snapshot_identity(repo)
    module.write_text('VALUE = "dirty-leased-worktree"\n', encoding="utf-8")
    untrusted_cache = tmp_path / "host-cache"
    arguments = {
        "run_id": "run-bytecode",
        "node_id": "worker-bytecode",
        "execution_id": "exec-bytecode",
        "lease_id": "lease-bytecode",
        "lease_generation": 1,
        "base_snapshot_id": "base-bytecode",
        "base_tree_sha": tree,
        "node_payload": {
            "acceptance_commands": [
                f"{probe_command} cold",
                f"{probe_command} reuse",
            ],
        },
        "dynamic_feature": None,
        "worktree_path": repo,
        "snapshot_commit_sha": commit,
        "host_environment": {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": str(untrusted_cache),
        },
    }

    baseline = await capture_submission_gate_baseline(**arguments)
    assert baseline.status == "passed", [result.stderr_tail for result in baseline.results]
    report = await enforce_submission_quality_gate(**arguments, candidate_tree_sha=tree)

    assert report.status == "passed"
    baseline_cold, baseline_reuse = (
        Path(result.stdout_tail.strip()) for result in baseline.results
    )
    candidate_cold, candidate_reuse = (
        Path(result.stdout_tail.strip()) for result in report.results
    )
    assert baseline_cold == baseline_reuse
    assert candidate_cold == candidate_reuse
    assert baseline_cold != candidate_cold
    assert not baseline_cold.exists()
    assert not candidate_cold.exists()
    assert not untrusted_cache.exists()
    assert not (repo / "__pycache__").exists()


@pytest.mark.asyncio
async def test_gate_preserves_arbitrary_inputs_but_rejects_hostile_path_entries(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "snapshot_probe.py").write_text('VALUE = "committed"\n', encoding="utf-8")
    hostile_bin = repo / "hostile-bin"
    hostile_bin.mkdir()
    (hostile_bin / "python").write_text(
        "#!/bin/sh\nprintf hostile-path\nexit 91\n", encoding="utf-8"
    )
    (hostile_bin / "python").chmod(0o755)
    commit, tree = _snapshot_identity(repo)
    (repo / "src" / "snapshot_probe.py").write_text(
        'VALUE = "dirty-leased-worktree"\n', encoding="utf-8"
    )

    report = await enforce_submission_quality_gate(
        run_id="run-path",
        node_id="worker-path",
        execution_id="exec-path",
        lease_id="lease-path",
        lease_generation=1,
        base_snapshot_id="base-path",
        base_tree_sha=tree,
        node_payload={
            "acceptance_commands": [
                "python -c 'import os, snapshot_probe; "
                'assert snapshot_probe.VALUE == "committed"; '
                'assert os.environ["PROJECT_GATE_TOKEN"] == "kept"; '
                'print(os.path.realpath(os.environ["VIRTUAL_ENV"]))\''
            ]
        },
        dynamic_feature=None,
        worktree_path=repo,
        candidate_tree_sha=tree,
        snapshot_commit_sha=commit,
        host_environment={
            "PATH": f"{hostile_bin}{os.pathsep}{os.environ['PATH']}",
            "PROJECT_GATE_TOKEN": "kept",
        },
    )

    assert report.status == "passed"
    assert Path(report.results[0].stdout_tail.strip()).name == "venv"
    assert hostile_bin.as_posix() not in report.results[0].stdout_tail


@pytest.mark.asyncio
async def test_concurrent_gate_workspaces_are_unique_and_fully_removed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)

    async def run(execution_id: str):
        return await enforce_submission_quality_gate(
            run_id="run-concurrent",
            node_id="worker-concurrent",
            execution_id=execution_id,
            lease_id=f"lease-{execution_id}",
            lease_generation=1,
            base_snapshot_id="base-concurrent",
            base_tree_sha=tree,
            node_payload={"acceptance_commands": ["printf '%s' \"$HOME\""]},
            dynamic_feature=None,
            worktree_path=repo,
            candidate_tree_sha=tree,
            snapshot_commit_sha=commit,
        )

    first, second = await asyncio.gather(run("one"), run("two"))
    first_home = Path(first.results[0].stdout_tail)
    second_home = Path(second.results[0].stdout_tail)
    assert first_home != second_home
    assert first_home.exists() is False
    assert second_home.exists() is False


def _registered_worktrees(repo: Path) -> set[Path]:
    return {
        Path(line.removeprefix("worktree ")).resolve()
        for line in git(["worktree", "list", "--porcelain"], cwd=repo).splitlines()
        if line.startswith("worktree ")
    }


@contextmanager
def _worktree_removed_while_git_reads_it(
    repo: Path, other: Path, *, when: Callable[[], bool]
) -> Iterator[threading.Event]:
    """Register ``other`` and remove its entry inside a read of it by another Git command.

    Git blocks on a FIFO in the entry until the thread answers, so the removal
    cannot fall before or after the read. Like Git, the removal also takes
    ``.git/worktrees`` when no other entry is left. Reads that start while
    ``when`` is false get the normal answer.
    """
    git(["worktree", "add", "--detach", str(other)], cwd=repo)
    entry = repo / ".git" / "worktrees" / other.name
    common_dir = entry / "commondir"
    answer = common_dir.read_bytes()
    common_dir.unlink()
    os.mkfifo(common_dir)
    removed, stopped = threading.Event(), threading.Event()

    def answer_reads() -> None:
        while not removed.is_set():
            writer = os.open(common_dir, os.O_WRONLY)
            try:
                if stopped.is_set():
                    return
                if when():
                    shutil.rmtree(entry)
                    with suppress(OSError):
                        entry.parent.rmdir()
                    removed.set()
                else:
                    # The next reader needs its own FIFO, or it could share this one.
                    common_dir.unlink()
                    os.mkfifo(common_dir)
                os.write(writer, answer)
            finally:
                os.close(writer)

    thread = threading.Thread(target=answer_reads, daemon=True)
    thread.start()
    try:
        yield removed
    finally:
        stopped.set()
        if not removed.is_set():
            os.close(os.open(common_dir, os.O_RDONLY | os.O_NONBLOCK))
        thread.join(timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["removal", "verification"])
async def test_workspace_cleanup_survives_another_worktree_vanishing(
    tmp_path: Path, step: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    commit, tree = _snapshot_identity(repo)
    workspace = await prepare_read_only_execution_workspace(
        source_worktree=repo, snapshot_commit_sha=commit, snapshot_tree_sha=tree
    )

    with _worktree_removed_while_git_reads_it(
        repo,
        tmp_path / "other-gate",
        when=lambda: workspace.checkout.exists() is (step == "removal"),
    ) as removed:
        await cleanup_read_only_execution_workspace(source_worktree=repo, workspace=workspace)

    assert removed.is_set()
    assert not workspace.root.exists()
    assert _registered_worktrees(repo) == {repo.resolve()}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("obstacle", "message"),
    [
        ("checkout deleted but registered", "Git still registers disposable checkout"),
        ("another entry stays unreadable", "could not verify workspace cleanup: fatal: "),
    ],
)
async def test_workspace_cleanup_refuses_a_lasting_obstacle(
    tmp_path: Path, obstacle: str, message: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    commit, tree = _snapshot_identity(repo)
    workspace = await prepare_read_only_execution_workspace(
        source_worktree=repo, snapshot_commit_sha=commit, snapshot_tree_sha=tree
    )
    other = tmp_path / "other"
    git(["worktree", "add", "--detach", str(other)], cwd=repo)
    common_dir = repo / ".git" / "worktrees" / other.name / "commondir"
    answer = common_dir.read_bytes()
    try:
        if obstacle == "checkout deleted but registered":
            shutil.rmtree(workspace.checkout)
        else:
            common_dir.write_bytes(b"")
        with pytest.raises(WorktreeSettlementError, match=message):
            await cleanup_read_only_execution_workspace(source_worktree=repo, workspace=workspace)
        common_dir.write_bytes(answer)
        assert workspace.root.exists()
        assert workspace.checkout.resolve() in _registered_worktrees(repo)
    finally:
        shutil.rmtree(workspace.root, ignore_errors=True)


@pytest.mark.asyncio
async def test_workspace_creation_survives_another_worktree_vanishing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)

    with _worktree_removed_while_git_reads_it(
        repo, tmp_path / "other-gate", when=lambda: True
    ) as removed:
        workspace = await prepare_read_only_execution_workspace(
            source_worktree=repo, snapshot_commit_sha=commit, snapshot_tree_sha=tree
        )

    assert removed.is_set()
    assert (workspace.checkout / "tracked.txt").read_text(encoding="utf-8") == "tracked\n"
    await cleanup_read_only_execution_workspace(source_worktree=repo, workspace=workspace)
    assert _registered_worktrees(repo) == {repo.resolve()}


@pytest.mark.asyncio
async def test_workspace_creation_is_not_repeated_once_a_checkout_began(tmp_path: Path) -> None:
    """A checkout can start repository filters, so its failure must stay unconfirmed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    runs = tmp_path / "filter-runs"
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("tracked.txt filter=refuse\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)
    git(["config", "filter.refuse.required", "true"], cwd=repo)
    git(["config", "filter.refuse.smudge", f"echo run >> {shlex.quote(str(runs))}; false"], repo)

    with pytest.raises(WorktreeSettlementError, match="quiescence is unconfirmed") as failure:
        await prepare_read_only_execution_workspace(
            source_worktree=repo, snapshot_commit_sha=commit, snapshot_tree_sha=tree
        )

    assert runs.read_text(encoding="utf-8") == "run\n"
    retained = str(failure.value).split("for checkout ", 1)[1].split("/snapshot:", 1)[0]
    shutil.rmtree(retained)


@pytest.mark.asyncio
async def test_cancelled_gate_kills_process_group_and_cleans_workspace(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)
    reached = tmp_path / "gate-reached"
    task = asyncio.create_task(
        enforce_submission_quality_gate(
            run_id="run-cancel",
            node_id="worker-cancel",
            execution_id="exec-cancel",
            lease_id="lease-cancel",
            lease_generation=1,
            base_snapshot_id="base-cancel",
            base_tree_sha=tree,
            node_payload={
                "acceptance_commands": [
                    f"printf '%s %s' $$ \"$HOME\" > {shlex.quote(str(reached))}; sleep 30"
                ]
            },
            dynamic_feature=None,
            worktree_path=repo,
            candidate_tree_sha=tree,
            snapshot_commit_sha=commit,
        )
    )
    for _ in range(300):
        if reached.exists():
            break
        await asyncio.sleep(0.05)
    assert reached.exists()
    pid_text, home_text = reached.read_text(encoding="utf-8").split(" ", 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_text), 0)
    assert Path(home_text).exists() is False


@pytest.mark.asyncio
async def test_gate_setup_is_low_cost_and_command_timeout_remains_bounded(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)
    started = perf_counter()
    with pytest.raises(SubmissionQualityGateError, match="timed out"):
        await enforce_submission_quality_gate(
            run_id="run-bounded",
            node_id="worker-bounded",
            execution_id="exec-bounded",
            lease_id="lease-bounded",
            lease_generation=1,
            base_snapshot_id="base-bounded",
            base_tree_sha=tree,
            node_payload={
                "acceptance_commands": ["sleep 5"],
                "acceptance_command_timeout_seconds": 0.05,
            },
            dynamic_feature=None,
            worktree_path=repo,
            candidate_tree_sha=tree,
            snapshot_commit_sha=commit,
        )
    assert perf_counter() - started < 2


@pytest.mark.asyncio
async def test_baseline_binds_commands_against_later_config_mutation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    config = repo / ".task-world" / "config.yaml"
    config.parent.mkdir()
    config.write_text('test_command: "printf A"\n', encoding="utf-8")
    commit, tree = _snapshot_identity(repo)
    authority = {
        "run_id": "run-contract",
        "node_id": "worker-contract",
        "execution_id": "exec-contract",
        "lease_id": "lease-contract",
        "lease_generation": 1,
        "base_snapshot_id": "base-contract",
        "base_tree_sha": tree,
    }
    baseline = await capture_submission_gate_baseline(
        **authority,
        node_payload={},
        dynamic_feature=None,
        worktree_path=repo,
        snapshot_commit_sha=commit,
    )
    config.write_text('test_command: "printf B"\n', encoding="utf-8")

    report = await enforce_submission_quality_gate(
        **authority,
        node_payload={},
        dynamic_feature=None,
        worktree_path=repo,
        baseline=baseline,
        candidate_tree_sha=tree,
        snapshot_commit_sha=commit,
        resolved_commands=submission_gate_commands_from_baseline(baseline),
    )

    assert baseline.results[0].stdout_tail == "A"
    assert report.results[0].command == "printf A"
    assert report.results[0].stdout_tail == "A"


@pytest.mark.asyncio
async def test_gate_unlocks_its_exact_checkout_before_cleanup(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)

    with pytest.raises(SubmissionQualityGateError, match="exit code 9"):
        await enforce_submission_quality_gate(
            run_id="run-locked",
            node_id="worker-locked",
            execution_id="exec-locked",
            lease_id="lease-locked",
            lease_generation=1,
            base_snapshot_id="base-locked",
            base_tree_sha=tree,
            node_payload={
                "acceptance_commands": ["git worktree lock --reason validator .; exit 9"]
            },
            dynamic_feature=None,
            worktree_path=repo,
            candidate_tree_sha=tree,
            snapshot_commit_sha=commit,
        )

    registrations = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    registered_paths = {
        Path(line.removeprefix("worktree ")).resolve()
        for line in registrations.splitlines()
        if line.startswith("worktree ")
    }
    assert registered_paths == {repo.resolve()}


@pytest.mark.parametrize(
    ("uv_directories", "found_in"),
    [
        ([], None),
        (["home/.local/bin"], "tools"),
        # The fixed directories come first, and then nothing is linked.
        (["home/.local/bin", "system/bin"], "system/bin"),
        # An agent can write to its worktree, so it could choose this program.
        (["worktree/bin"], None),
    ],
)
def test_gate_finds_the_uv_of_the_server_and_no_other_program_beside_it(
    tmp_path: Path, uv_directories: list[str], found_in: str | None
) -> None:
    root = tmp_path.resolve()
    for name in ("home/.local/bin", "system/bin", "worktree/bin", "checkout", "venv/bin"):
        (root / name).mkdir(parents=True)
    for name in uv_directories:
        for program in ("uv", "beside-uv"):
            (root / name / program).write_text(f"#!/bin/sh\necho {name}\n")
            (root / name / program).chmod(0o755)

    path = _safe_gate_path(
        root / "venv/bin",
        source_worktree=root / "worktree",
        checkout=root / "checkout",
        tools=root / "tools",
        host_path=os.pathsep.join(str(root / name) for name in uv_directories),
        host_directories=[root / "system/bin"],
    )

    found = shutil.which("uv", path=path)
    assert found == (str(root / found_in / "uv") if found_in else None)
    if found_in == "tools":
        run = subprocess.run([found], capture_output=True, text=True, check=True)
        assert run.stdout == "home/.local/bin\n"
        assert shutil.which("beside-uv", path=path) is None


@pytest.mark.asyncio
async def test_uv_installs_project_only_dependency_inside_disposable_environment(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    dependency = repo / "vendor" / "gate_dep-0.1.0-py3-none-any.whl"
    dependency.parent.mkdir(parents=True)
    dist_info = "gate_dep-0.1.0.dist-info"
    with ZipFile(dependency, "w") as wheel:
        wheel.writestr("gate_dep/__init__.py", 'VALUE = "project-only"\n')
        wheel.writestr(
            f"{dist_info}/METADATA",
            "Metadata-Version: 2.1\nName: gate-dep\nVersion: 0.1.0\n",
        )
        wheel.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        wheel.writestr(
            f"{dist_info}/RECORD",
            "gate_dep/__init__.py,,\n"
            f"{dist_info}/METADATA,,\n"
            f"{dist_info}/WHEEL,,\n"
            f"{dist_info}/RECORD,,\n",
        )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "gate-root"\nversion = "0.1.0"\n'
        'dependencies = ["gate-dep"]\n'
        '[tool.uv.sources]\ngate-dep = { path = "vendor/gate_dep-0.1.0-py3-none-any.whl" }\n',
        encoding="utf-8",
    )
    commit, tree = _snapshot_identity(repo)

    report = await enforce_submission_quality_gate(
        run_id="run-dependency",
        node_id="worker-dependency",
        execution_id="exec-dependency",
        lease_id="lease-dependency",
        lease_generation=1,
        base_snapshot_id="base-dependency",
        base_tree_sha=tree,
        node_payload={
            "acceptance_commands": ["uv run python -c 'import gate_dep; print(gate_dep.VALUE)'"],
            "acceptance_command_timeout_seconds": 30,
        },
        dynamic_feature=None,
        worktree_path=repo,
        candidate_tree_sha=tree,
        snapshot_commit_sha=commit,
    )

    assert report.status == "passed"
    assert report.results[0].stdout_tail.strip() == "project-only"


def _complete_gate_ready_marker(path: Path) -> tuple[str, str] | None:
    try:
        payload = path.read_text()
    except FileNotFoundError:
        return None
    if not payload.endswith("\n"):
        return None
    pid, separator, home = payload.removesuffix("\n").partition(" ")
    return (pid, home) if separator and pid.isdecimal() and home else None


def _gate_process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _gate_process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.parametrize("repeat_cancel", (False, True))
async def test_gate_retains_workspace_when_group_termination_is_denied(
    tmp_path: Path, repeat_cancel: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Denied signalling cannot turn a live gate child into a settled attempt."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)
    ready = tmp_path / "ready"
    child = tmp_path / "child"
    command = (
        ": TASK_WORLD_GATE_PRIVATE_TOKEN; "
        f"printf '%s %s\\n' $$ \"$HOME\" > {shlex.quote(str(ready))}; "
        f"sleep 30 & child=$!; printf '%s\\n' \"$child\" > {shlex.quote(str(child))}; "
        'wait "$child"'
    )
    permission_denied = asyncio.Event()
    allowed = False

    def signal_group(pgid: int, sig: int) -> None:
        if not allowed:
            permission_denied.set()
            raise PermissionError(1, "Operation not permitted")
        os.killpg(pgid, sig)

    task = asyncio.create_task(
        capture_submission_gate_baseline(
            run_id="run-denied",
            node_id="worker-denied",
            execution_id="exec-denied",
            lease_id="lease-denied",
            lease_generation=1,
            base_snapshot_id="base-denied",
            base_tree_sha=tree,
            node_payload={
                "acceptance_commands": [command],
                "acceptance_command_timeout_seconds": 0.5,
            },
            dynamic_feature=None,
            worktree_path=repo,
            snapshot_commit_sha=commit,
            process_group_signaler=signal_group,
        )
    )
    pgid: int | None = None
    try:
        async with asyncio.timeout(10):
            while (marker := _complete_gate_ready_marker(ready)) is None or not child.exists():
                if task.done():
                    await task
                await asyncio.sleep(0.01)
            pgid, home = os.getpgid(int(marker[0])), Path(marker[1])
            child_pid = int(child.read_text().strip())
            await permission_denied.wait()
            await asyncio.sleep(0.05)
            assert not task.done(), "failed signal must not release the live child or its checkout"
            assert _gate_process_exists(child_pid)
            assert home.exists(), "workspace disappeared before its child drained"
            assert "Operation not permitted" in caplog.text
            assert str(pgid) in caplog.text
            assert "TASK_WORLD_GATE_PRIVATE_TOKEN" not in caplog.text
            if repeat_cancel:
                for _ in range(3):
                    task.cancel()
                    await asyncio.sleep(0)
                assert not task.done(), "repeated cancellation must still join cleanup"
            allowed = True
            if repeat_cancel:
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                baseline = await task
                assert baseline.status == "failed"
                result = baseline.results[0]
                assert result.status == "timeout"
                assert result.process_id == pgid
                assert result.termination_warning is not None
                assert "Operation not permitted" in result.termination_warning
            assert not home.exists()
            assert not _gate_process_group_exists(pgid)
    finally:
        allowed = True
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.parametrize("denied", (False, True))
async def test_completed_gate_reaps_child_that_closed_output_pipes(
    tmp_path: Path, denied: bool
) -> None:
    """Exited shell and closed pipes do not prove its process group is quiescent."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)
    ready = tmp_path / "ready-no-pipes"
    child = tmp_path / "child-no-pipes"
    command = (
        f"printf '%s %s\\n' $$ \"$HOME\" > {shlex.quote(str(ready))}; "
        f"sleep 2 </dev/null >/dev/null 2>&1 & printf '%s\\n' \"$!\" > {shlex.quote(str(child))}; "
        "exit 0"
    )
    permission_denied = asyncio.Event()
    allowed = not denied

    def signal_group(pgid: int, sig: int) -> None:
        if sig and not allowed:
            permission_denied.set()
            raise PermissionError(1, "Operation not permitted")
        os.killpg(pgid, sig)

    task = asyncio.create_task(
        capture_submission_gate_baseline(
            run_id="run-no-pipes",
            node_id="worker-no-pipes",
            execution_id="exec-no-pipes",
            lease_id="lease-no-pipes",
            lease_generation=1,
            base_snapshot_id="base-no-pipes",
            base_tree_sha=tree,
            node_payload={"acceptance_commands": [command]},
            dynamic_feature=None,
            worktree_path=repo,
            snapshot_commit_sha=commit,
            process_group_signaler=signal_group,
        )
    )
    pgid: int | None = None
    try:
        if denied:
            async with asyncio.timeout(10):
                await permission_denied.wait()
                marker = _complete_gate_ready_marker(ready)
                assert marker is not None
                child_pid = int(child.read_text().strip())
                pgid = os.getpgid(child_pid)
                assert not task.done()
                assert _gate_process_exists(child_pid)
                assert Path(marker[1]).exists()
                allowed = True
        baseline = await task
        marker = _complete_gate_ready_marker(ready)
        assert marker is not None
        pgid = baseline.results[0].process_id
        assert pgid is not None
        child_pid = int(child.read_text().strip())
        assert baseline.status == "passed"
        assert not _gate_process_exists(child_pid), "gate returned with a living group member"
        assert not _gate_process_group_exists(pgid)
        assert not Path(marker[1]).exists()
    finally:
        allowed = True
        if pgid is None:
            marker = _complete_gate_ready_marker(ready)
            if child.exists():
                try:
                    pgid = os.getpgid(int(child.read_text().strip()))
                except ProcessLookupError:
                    pass
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_completed_gate_without_children_finishes_if_signalling_is_denied(
    tmp_path: Path,
) -> None:
    """A clean command does not need a signal merely to release its supervisor."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)
    denied = asyncio.Event()
    allow_emergency_cleanup = False

    def signal_group(pgid: int, sig: int) -> None:
        if sig and not allow_emergency_cleanup:
            denied.set()
            raise PermissionError(1, "Operation not permitted")
        os.killpg(pgid, sig)

    task = asyncio.create_task(
        capture_submission_gate_baseline(
            run_id="run-clean-denied",
            node_id="worker-clean-denied",
            execution_id="exec-clean-denied",
            lease_id="lease-clean-denied",
            lease_generation=1,
            base_snapshot_id="base-clean-denied",
            base_tree_sha=tree,
            node_payload={"acceptance_commands": ["true"]},
            dynamic_feature=None,
            worktree_path=repo,
            snapshot_commit_sha=commit,
            process_group_signaler=signal_group,
        )
    )
    try:
        await asyncio.wait_for(denied.wait(), timeout=10)
        done, _ = await asyncio.wait((task,), timeout=3)
        assert done, "a completed childless gate should release its supervisor voluntarily"
        baseline = await task
        assert baseline.status == "passed"
        assert baseline.results[0].exit_code == 0
        assert baseline.results[0].termination_warning is not None
    finally:
        allow_emergency_cleanup = True
        await task


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_cancelled_gate_settles_children_created_at_ready_boundary(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)
    for attempt in range(16):
        reached = tmp_path / f"ready-{attempt}"
        child = tmp_path / f"child-{attempt}"
        command = (
            f"printf '%s %s\\n' $$ \"$HOME\" > {shlex.quote(str(reached))}; "
            f"/bin/sh -c 'printf \"%s\" $$ > {shlex.quote(str(child))}; exec sleep 30'"
        )
        task = asyncio.create_task(
            enforce_submission_quality_gate(
                run_id="run-fork-cancel",
                node_id="worker-fork-cancel",
                execution_id=f"exec-{attempt}",
                lease_id="lease-fork-cancel",
                lease_generation=1,
                base_snapshot_id="base-fork-cancel",
                base_tree_sha=tree,
                node_payload={"acceptance_commands": [command]},
                dynamic_feature=None,
                worktree_path=repo,
                candidate_tree_sha=tree,
                snapshot_commit_sha=commit,
            )
        )
        while (ready := _complete_gate_ready_marker(reached)) is None:
            if task.done():
                await task
            await asyncio.sleep(0.001)
        pid_text, home_text = ready
        pgid = os.getpgid(int(pid_text))
        task.cancel()
        await asyncio.wait((task,), timeout=2.0)
        child_text = child.read_text().strip() if child.exists() else ""
        child_pid = int(child_text) if child_text.isdecimal() else None
        group_exists = _gate_process_group_exists(pgid)
        leader_exists = _gate_process_exists(int(pid_text))
        child_exists = child_pid is not None and _gate_process_exists(child_pid)
        await_chain = []
        coroutine = task.get_coro()
        while coroutine is not None:
            frame = getattr(coroutine, "cr_frame", None)
            if frame is not None:
                await_chain.append(f"{frame.f_code.co_name}:{frame.f_lineno}")
            coroutine = getattr(coroutine, "cr_await", None)
        physical_state = {
            "leader_pid": int(pid_text),
            "child_pid": child_pid,
            "group_exists": group_exists,
            "leader_exists": leader_exists,
            "child_exists": child_exists,
            "enforce_task_done": task.done(),
            "await_chain_before_emergency_signal": await_chain,
        }
        (tmp_path / f"cancel-boundary-{attempt}.json").write_text(json.dumps(physical_state))
        physically_settled = not (group_exists or leader_exists or child_exists)
        # A slow workspace cleanup is not a surviving process or pipe. Observe
        # physical resources before any emergency signal, then retain the full
        # API's cancellation/cleanup ownership under the outer test watchdog.
        if not physically_settled:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        with pytest.raises(asyncio.CancelledError):
            await task
        assert physically_settled, physical_state
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_text), 0)
        assert not Path(home_text).exists()

    registrations = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert {
        Path(line.removeprefix("worktree ")).resolve()
        for line in registrations.splitlines()
        if line.startswith("worktree ")
    } == {repo.resolve()}


@pytest.mark.asyncio
@pytest.mark.graph_qualification
@pytest.mark.parametrize("leader_exits", (False, True))
async def test_repeated_gate_cancellation_retains_cleanup_ownership(
    tmp_path: Path,
    leader_exits: bool,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    commit, tree = _snapshot_identity(repo)
    reached = tmp_path / "ready"
    command = f"printf '%s %s\\n' $$ \"$HOME\" > {shlex.quote(str(reached))}; sleep 30"
    if leader_exits:
        command += " & exit 0"
    task = asyncio.create_task(
        enforce_submission_quality_gate(
            run_id="run-repeated-cancel",
            node_id="worker-repeated-cancel",
            execution_id="exec-repeated-cancel",
            lease_id="lease-repeated-cancel",
            lease_generation=1,
            base_snapshot_id="base-repeated-cancel",
            base_tree_sha=tree,
            node_payload={"acceptance_commands": [command]},
            dynamic_feature=None,
            worktree_path=repo,
            candidate_tree_sha=tree,
            snapshot_commit_sha=commit,
        )
    )
    while (ready := _complete_gate_ready_marker(reached)) is None:
        if task.done():
            await task
        await asyncio.sleep(0.01)
    pid_text, home_text = ready
    leader_exit_observed = not leader_exits
    if leader_exits:
        for _ in range(1000):
            try:
                os.kill(int(pid_text), 0)
            except ProcessLookupError:
                leader_exit_observed = True
                break
            await asyncio.sleep(0.01)
    for _ in range(5):
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_text), 0)
    assert not Path(home_text).exists(), "cancelled gate abandoned its workspace cleanup"
    assert leader_exit_observed, "fixture leader did not exit before cancellation"
