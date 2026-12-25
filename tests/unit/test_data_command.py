"""One supervised program command: what it may publish, and what stops it."""

from __future__ import annotations

from collections.abc import Iterator
import json
from pathlib import Path
import shutil
import sys
from typing import Any

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import ProgramCommand
from orchestrator.graph import ProgramCommandReceipt
from orchestrator.graph_runtime.data_command import DataCommandError, execute_program_command
from orchestrator.workflow import GraphFinalizationBaselineAccepted
from tests.unit.git_helpers import _git


def _command(code: str, **settings: Any) -> ProgramCommand:
    return ProgramCommand(argv=[sys.executable, "-I", "-c", code], **settings)


@pytest.fixture(scope="module")
def project(_unit_base_repo: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """A project no command may change. Each command runs in its own checkout."""
    repo = tmp_path_factory.mktemp("observed") / "repo"
    shutil.copytree(_unit_base_repo, repo)
    yield repo
    assert not _git(["status", "--porcelain"], repo)
    assert len(_git(["worktree", "list"], repo).splitlines()) == 1


async def _observe(
    project: Path,
    command: ProgramCommand,
    inputs: dict[str, dict[str, Any]] | None = None,
    **operation: Any,
) -> tuple[dict[str, Any], ProgramCommandReceipt]:
    head, tree = _git(["rev-parse", "HEAD", "HEAD^{tree}"], project).splitlines()
    return await execute_program_command(
        baseline=GraphFinalizationBaselineAccepted(
            run_id="observation",
            worktree_path=str(project),
            accepted_tree_sha=tree,
            head_commit=head,
        ),
        operation={
            "handler": "command",
            "binding": "observe",
            "command": command.model_dump(mode="json"),
            **operation,
        },
        inputs=inputs or {},
        execution_id="execution",
        snapshot_id="routine-snapshot",
        store=FilesystemArtifactStore(project.parent / "artifacts"),
    )


@pytest.mark.parametrize(
    "command, reason",
    [
        (_command("""print('{"status":413}'); raise SystemExit(7)"""), "exit 7"),
        (ProgramCommand(argv=["/nonexistent/observer"]), "launch failed"),
        (_command("import time; time.sleep(15)", timeout_seconds=1), "timeout after 1s"),
        (_command("print('invalid')"), "one valid JSON"),
        (_command("""print('{"status":200,"status":413}')"""), "one valid JSON"),
        (_command("""print('{"status":NaN}')"""), "one valid JSON"),
        (_command("""print('{"status":1e999}')"""), "one valid JSON"),
        (_command("""print('["status"]')"""), "one valid JSON"),
        (_command("""print('{} {}')"""), "one valid JSON"),
        (_command("print('x'*1000000)", max_output_bytes=256), "output limit of 256 bytes"),
        (
            _command("import sys; print('x'*1000000, file=sys.stderr)", max_output_bytes=256),
            "output limit of 256 bytes",
        ),
        (
            _command(
                "from pathlib import Path; Path('README.md').write_text('edited'); print('{}')"
            ),
            "differs from accepted snapshot",
        ),
        (
            _command("from pathlib import Path; Path('extra').write_text('new'); print('{}')"),
            "untracked source file",
        ),
    ],
    ids=[
        "exit-code",
        "lost-executable",
        "timeout",
        "not-json",
        "repeated-key",
        "not-a-number",
        "overflow",
        "not-an-object",
        "two-values",
        "oversized-output",
        "oversized-diagnostics",
        "edited-checkout",
        "added-file",
    ],
)
async def test_a_failed_command_yields_no_observation(
    project: Path, command: ProgramCommand, reason: str
) -> None:
    with pytest.raises(DataCommandError, match=reason):
        await _observe(project, command)


async def test_output_at_the_limit_is_an_observation(project: Path) -> None:
    text = json.dumps({"text": "x" * 40})
    exact = _command(f"import sys; sys.stdout.write({text!r})", max_output_bytes=len(text))
    observation, _receipt = await _observe(project, exact)
    assert observation == json.loads(text)
    with pytest.raises(DataCommandError, match="output limit"):
        await _observe(project, exact.model_copy(update={"max_output_bytes": len(text) - 1}))


@pytest.mark.parametrize("trash", [["document"], []], ids=["nonempty", "empty"])
async def test_a_conditional_command_runs_only_for_a_nonempty_input(
    project: Path, tmp_path: Path, trash: list[str]
) -> None:
    ran = tmp_path / "ran"
    previous = {"status": 413, "trash": trash}

    observation, receipt = await _observe(
        project,
        _command(
            f"from pathlib import Path; Path({str(ran)!r}).touch(); "
            """print('{"status":200,"trash":[]}')"""
        ),
        {"previous": previous},
        when={"port": "previous", "nonempty": "trash"},
    )

    assert ran.exists() is bool(trash)
    if trash:
        assert observation == {"status": 200, "trash": []}
        assert (receipt.source, receipt.exit_code) == ("data_command", 0)
        assert receipt.stdout_ref is not None
    else:
        assert observation == previous
        assert (receipt.source, receipt.exit_code) == ("condition_passthrough", None)
        assert receipt.stdout_ref is None
