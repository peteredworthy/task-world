"""Frozen model-evaluation inputs are authority, not caller assertions."""

from pathlib import Path
from typing import Any

from httpx import AsyncClient
import pytest

from orchestrator.graph_runtime import (
    EvaluationAdmissionError,
    inspect_frozen_evaluation_source,
    prepare_frozen_evaluation_repository,
)
from tests.git_repositories import git
from tests.integration.signal_helpers import DrainFn


pytestmark = pytest.mark.graph_qualification


async def test_five_case_manifest_exposes_frozen_inputs_and_protected_oracle(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
) -> None:
    client, _, _, _, _ = _shared_app_fixture
    response = await client.get("/api/runs/reliable-plan-evaluation/manifest")
    assert response.status_code == 200, response.text
    card = response.json()
    assert {case["case_id"] for case in card["fixtures"]} == {
        "single-batch",
        "dependent-batches",
        "correction",
        "plan-amendment",
        "verifier-negative",
    }
    assert card["oracle_sha256"].startswith("sha256:")
    for case in card["fixtures"]:
        assert case["fixture_sha256"].startswith("sha256:")
        assert case["files"]
        assert case["routine_sha256"].startswith("sha256:")
        assert case["task"]


async def test_caller_cannot_self_authorize_an_evaluation_run(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
    repo_name: str,
) -> None:
    client, _, _, _, _ = _shared_app_fixture
    response = await client.post(
        "/api/runs",
        json={
            "routine_id": "simple-routine",
            "repo_name": repo_name,
            "branch": "main",
            "config": {
                "_reliable_plan_evaluation": {
                    "case_id": "verifier-negative",
                    "batch_reference": "rpe_batch_" + "a" * 40,
                    "reference": "rpe_case_" + "b" * 40,
                }
            },
        },
    )
    assert response.status_code == 422, response.text
    assert "server-owned" in response.text


def test_git_ignored_extra_file_is_still_an_unfrozen_model_input(tmp_path: Path) -> None:
    repository = tmp_path / "source"
    prepare_frozen_evaluation_repository(repository, "single-batch")
    (repository / ".git" / "info" / "exclude").write_text("unfrozen.py\n")
    (repository / "unfrozen.py").write_text("raise RuntimeError('unfrozen model input')\n")
    assert git(["status", "--porcelain"], cwd=repository) == ""
    with pytest.raises(EvaluationAdmissionError, match="unexpected input"):
        inspect_frozen_evaluation_source(repository, "single-batch", "main")


def test_only_the_exact_frozen_commit_is_an_evaluation_source(tmp_path: Path) -> None:
    repository = tmp_path / "source"
    tree = prepare_frozen_evaluation_repository(repository, "single-batch")
    assert inspect_frozen_evaluation_source(repository, "single-batch", "main") == tree
    with pytest.raises(EvaluationAdmissionError, match="Needed a single revision"):
        inspect_frozen_evaluation_source(repository, "single-batch", "absent")

    git(["config", "user.name", "Test"], cwd=repository)
    git(["config", "user.email", "test@example.com"], cwd=repository)
    spec = repository / "CASE_SPEC.md"
    frozen = spec.read_bytes()
    for content, mode, reason in (
        (frozen + b"unfrozen\n", 0o644, "differ from the frozen case"),
        (frozen, 0o755, "cannot contain symlinks"),
    ):
        spec.write_bytes(content)
        spec.chmod(mode)
        git(["commit", "-qam", "Change the frozen source"], cwd=repository)
        with pytest.raises(EvaluationAdmissionError, match=reason):
            inspect_frozen_evaluation_source(repository, "single-batch", "main")


async def test_preflight_refuses_unavailable_frozen_model_arm(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
) -> None:
    client, _, _, _, app = _shared_app_fixture
    app.state.codex_models_fn = lambda: ["a-different-model"]
    card = (await client.get("/api/runs/reliable-plan-evaluation/manifest")).json()
    response = await client.post(
        "/api/runs/reliable-plan-evaluation/preflight",
        json={
            "card_sha256": card["card_sha256"],
            "selected_runner_type": "codex_server",
            "cases": [
                {"case_id": case["case_id"], "repo_name": case["case_id"], "branch": "main"}
                for case in card["fixtures"]
            ],
        },
    )
    assert response.status_code == 422
    assert "frozen evaluation arm unavailable" in response.text
    assert "gpt-5.6-sol" in response.text and "gpt-5.6-luna" in response.text


async def test_exact_git_oracle_rejects_an_extra_ignored_symlink(tmp_path: Path) -> None:
    import subprocess

    from orchestrator.graph_runtime import (
        inspect_evaluation_tree_async,
        prepare_frozen_evaluation_repository,
    )

    repository = tmp_path / "candidate"
    prepare_frozen_evaluation_repository(repository, "single-batch")

    def git(*args: str) -> str:
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Oracle Test",
                "-c",
                "user.email=oracle@example.invalid",
                *args,
            ],
            cwd=repository,
            text=True,
        ).strip()

    (repository / "single.txt").write_text("single-ok\n")
    git("add", "single.txt")
    git("commit", "-q", "-m", "Complete the exact product")
    exact_tree = git("rev-parse", "HEAD^{tree}")
    assert await inspect_evaluation_tree_async(repository, "single-batch", exact_tree) == ()
    # The old runtime-ignore exception examined this symlink's blob as text
    # and skipped the entry before checking either its type or its extra path.
    (repository / ".gitignore").symlink_to(".orchestrator/")
    git("add", ".gitignore")
    git("commit", "-q", "-m", "Add an unfrozen ignore symlink")
    bad_tree = git("rev-parse", "HEAD^{tree}")
    assert await inspect_evaluation_tree_async(repository, "single-batch", bad_tree)
