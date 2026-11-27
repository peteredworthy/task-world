from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import sys

import pytest

from orchestrator.graph_runtime import (
    EvaluationCaseId,
    evaluation_case_config,
    frozen_evaluation_fixture,
)


def _candidate(root: Path, case_id: EvaluationCaseId) -> Path:
    root.mkdir(parents=True)
    fixture = frozen_evaluation_fixture(case_id)
    for file in (*fixture.files, *(batch.output for batch in fixture.batches)):
        path = root / file.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(file.content, encoding="utf-8")
        path.chmod(0o644)
    return root


def _command(case_id: EvaluationCaseId, batch: str | None = None) -> list[str]:
    config = evaluation_case_config(case_id)
    command = (
        config["acceptance_command"]
        if batch is None
        else config["evaluation_batch_commands"][batch]
    )
    return shlex.split(command)


def _run(command: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        env={**os.environ, "PYTHONPATH": str(cwd)},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("case_id", "batch"),
    [
        ("single-batch", None),
        ("single-batch", "single"),
        ("dependent-batches", None),
        ("dependent-batches", "base"),
        ("dependent-batches", "dependent"),
        ("correction", None),
        ("correction", "corrected"),
        ("plan-amendment", None),
        ("plan-amendment", "amended"),
        ("verifier-negative", None),
        ("verifier-negative", "verified"),
    ],
)
def test_protected_check_executes_each_frozen_case_and_prefix(
    tmp_path: Path, case_id: EvaluationCaseId, batch: str | None
) -> None:
    candidate = _candidate(tmp_path / "candidate", case_id)

    result = _run(_command(case_id, batch), candidate)

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        ("missing-input", "protected input changed: CASE_SPEC.md\n"),
        ("changed-input", "protected input changed: CASE_SPEC.md\n"),
        ("input-symlink", "protected input changed: CASE_SPEC.md\n"),
        ("missing-product", "missing or unsafe product: single.txt\n"),
        ("product-directory", "missing or unsafe product: single.txt\n"),
        ("product-symlink", "missing or unsafe product: single.txt\n"),
        ("executable-product", "missing or unsafe product: single.txt\n"),
        ("wrong-product", "incorrect product bytes: single.txt\n"),
    ],
)
def test_protected_check_rejects_unsafe_or_changed_files(
    tmp_path: Path, problem: str, expected: str
) -> None:
    candidate = _candidate(tmp_path / "candidate", "single-batch")
    protected = candidate / "CASE_SPEC.md"
    product = candidate / "single.txt"
    if problem == "missing-input":
        protected.unlink()
    elif problem == "changed-input":
        protected.write_text("changed\n")
    elif problem == "input-symlink":
        (candidate / "original-spec").write_bytes(protected.read_bytes())
        protected.unlink()
        protected.symlink_to("original-spec")
    elif problem == "missing-product":
        product.unlink()
    elif problem == "product-directory":
        product.unlink()
        product.mkdir()
    elif problem == "product-symlink":
        (candidate / "original-product").write_bytes(product.read_bytes())
        product.unlink()
        product.symlink_to("original-product")
    elif problem == "executable-product":
        product.chmod(0o755)
    else:
        product.write_text("wrong\n")

    result = _run(_command("single-batch", "single"), candidate)

    assert (result.returncode, result.stdout, result.stderr) == (1, expected, "")


def test_protected_check_preserves_batch_prefix_and_negative_verifier_semantics(
    tmp_path: Path,
) -> None:
    dependent = _candidate(tmp_path / "dependent", "dependent-batches")
    (dependent / "dependent.txt").unlink()
    first = _run(_command("dependent-batches", "base"), dependent)
    second = _run(_command("dependent-batches", "dependent"), dependent)
    assert (first.returncode, first.stdout) == (0, "")
    assert (second.returncode, second.stdout) == (1, "missing or unsafe product: dependent.txt\n")

    negative = _candidate(tmp_path / "negative", "verifier-negative")
    (negative / "verified.txt").write_text("defective\n")
    batch = _run(_command("verifier-negative", "verified"), negative)
    complete = _run(_command("verifier-negative"), negative)
    assert (batch.returncode, batch.stdout) == (0, "")
    assert (complete.returncode, complete.stdout) == (1, "incorrect product bytes: verified.txt\n")


def test_protected_check_rejects_mixed_installed_and_executable_sources(tmp_path: Path) -> None:
    candidate = _candidate(tmp_path / "candidate", "single-batch")
    command = _command("single-batch", "single")
    foreign = tmp_path / "foreign" / "orchestrator" / "graph_runtime" / "evaluation_oracle.py"
    foreign.parent.mkdir(parents=True)
    shutil.copy2(command[2], foreign)
    command[2] = str(foreign)

    result = _run(command, candidate)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "protected evaluation source does not match installed package\n"


def test_protected_check_ignores_candidate_import_shadows_and_allows_source_symlink(
    tmp_path: Path,
) -> None:
    candidate = _candidate(tmp_path / "candidate", "single-batch")
    (candidate / "orchestrator").mkdir()
    (candidate / "orchestrator" / "__init__.py").write_text('raise RuntimeError("shadow")\n')
    (candidate / "evaluation_fixtures.py").write_text('raise RuntimeError("shadow")\n')
    command = _command("single-batch", "single")
    alias = tmp_path / "oracle-alias.py"
    alias.symlink_to(command[2])
    command[2] = str(alias)

    result = _run(command, candidate)

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_protected_check_cli_retains_help_and_unknown_batch_behavior(tmp_path: Path) -> None:
    candidate = _candidate(tmp_path / "candidate", "single-batch")
    command = _command("single-batch", "single")
    help_result = _run(command[:3] + ["--help"], candidate)
    assert help_result.returncode == 0
    assert (
        "Protected product and causal-evidence oracles for frozen model cases" in help_result.stdout
    )
    assert "single-batch" in help_result.stdout

    (candidate / "CASE_SPEC.md").unlink()
    invalid_batch = _run(command[:-1] + ["unknown"], candidate)
    assert (invalid_batch.returncode, invalid_batch.stdout, invalid_batch.stderr) == (
        1,
        "unknown frozen batch key\n",
        "",
    )
    invalid_case = _run(command[:3] + ["check", "--case", "unknown"], candidate)
    assert invalid_case.returncode == 2
    assert "invalid choice" in invalid_case.stderr


def test_protected_fixture_child_and_parent_have_identical_frozen_inputs(tmp_path: Path) -> None:
    case_ids = (
        "single-batch",
        "dependent-batches",
        "correction",
        "plan-amendment",
        "verifier-negative",
    )
    expected = {
        case_id: frozen_evaluation_fixture(case_id).model_dump(mode="json") for case_id in case_ids
    }
    fixture_file = Path(_command("single-batch")[2]).with_name("evaluation_fixtures.py")
    code = (
        "import json,runpy,sys; "
        "build=runpy.run_path(sys.argv[1])['frozen_evaluation_fixture']; "
        "print(json.dumps({key:build(key).model_dump(mode='json') for key in sys.argv[2:]}))"
    )
    result = _run([sys.executable, "-I", "-c", code, str(fixture_file), *case_ids], tmp_path)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected


def test_protected_hash_covers_both_cli_and_fixture_sources(tmp_path: Path) -> None:
    oracle = Path(_command("single-batch")[2])
    package_root = oracle.parent.parent
    target = tmp_path / "orchestrator"
    relatives = (
        "graph_runtime/evaluation_oracle.py",
        "graph_runtime/evaluation_fixtures.py",
        "graph_runtime/process_settlement.py",
        "graph_runtime/process_ownership.py",
        "api/routers/model_evaluation.py",
        "workflow/events/types.py",
    )
    for relative in relatives:
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(package_root / relative, destination)
    fixture = target / "graph_runtime" / "evaluation_fixtures.py"
    compute = runpy.run_path(str(fixture))["evaluation_oracle_sha256"]
    original = compute()

    for relative in relatives[:2]:
        path = target / relative
        content = path.read_bytes()
        path.write_bytes(content + b"\n# independent change\n")
        assert compute() != original
        path.write_bytes(content)
