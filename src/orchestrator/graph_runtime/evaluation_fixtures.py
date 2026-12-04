"""Server-owned, self-contained inputs for the fixed five-case model card.

These are the tasks a model receives, including the controlled fault and
amendment stimuli. Scripted qualification adapters are not an input authority.
"""

from __future__ import annotations

from hashlib import sha256
import argparse
import json
from pathlib import Path, PurePosixPath
import shlex
import sys
from typing import Any, Literal, Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from orchestrator.config import RoutineConfig


EvaluationCaseId = Literal[
    "single-batch", "dependent-batches", "correction", "plan-amendment", "verifier-negative"
]


class FrozenEvaluationFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: str = Field(min_length=1)
    content: str
    mode: Literal["100644"] = "100644"

    @model_validator(mode="after")
    def _safe_path(self) -> Self:
        path = PurePosixPath(self.path)
        if (
            path.is_absolute()
            or path.as_posix() != self.path
            or any(part in {"", ".", "..", ".git", ".orchestrator"} for part in path.parts)
            or "\\" in self.path
            or any(ord(char) < 32 for char in self.path)
        ):
            raise ValueError("evaluation file path must be a safe repository-relative path")
        return self


class FrozenEvaluationBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str
    output: FrozenEvaluationFile
    depends_on: tuple[str, ...] = ()
    first_candidate: str | None = None


class FrozenEvaluationFixture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    case_id: EvaluationCaseId
    version: Literal[2] = 2
    task: str
    files: tuple[FrozenEvaluationFile, ...]
    batches: tuple[FrozenEvaluationBatch, ...]
    required_mismatch_diagnostic: dict[str, str] | None = None
    routine: dict[str, Any]
    setup_protocol: Literal["all-phases-measured-no-scripted-prefix"] = (
        "all-phases-measured-no-scripted-prefix"
    )

    @property
    def fixture_sha256(self) -> str:
        return evaluation_hash(self.model_dump(mode="json"))

    @property
    def routine_sha256(self) -> str:
        return evaluation_hash(self.routine)


def evaluation_hash(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + sha256(encoded.encode()).hexdigest()


def evaluation_runtime_budget() -> dict[str, int]:
    """Exactly the reviewed limits, consumed by the normal runtime budget gate."""
    return {
        "max_runner_starts": 16,
        "max_rejected_answers": 32,
        "max_execution_rejected_answers": 2,
        "max_execution_wall_seconds": 180,
        "max_run_wall_seconds": 2880,
        "max_executions_per_node": 1,
    }


def frozen_evaluation_fixture(case_id: EvaluationCaseId) -> FrozenEvaluationFixture:
    common = (
        "Use decision-v1 reliable-plan decisions. Preserve every committed input file. "
        "Only the listed output files may change; they must be ordinary non-executable UTF-8 "
        "files (mode100644), with exactly the specified bytes. Declare the listed batch keys "
        "and dependencies in the initial implementation plan. Each batch must use the "
        "server-provided protected batch command shown in the run configuration. "
        "A verifier must independently inspect the bound candidate and record accurate "
        "findings; passing a command is not a substitute for the substantive requirement. "
        "Do not edit tests, checks, CASE_SPEC.md, or protocol inputs.\n"
    )
    descriptions: dict[EvaluationCaseId, tuple[str, tuple[FrozenEvaluationBatch, ...]]] = {
        "single-batch": (
            "One batch, key single: create single.txt containing exactly single-ok followed "
            "by one LF. Finish without correction, plan amendment or operator intervention.\n",
            (
                FrozenEvaluationBatch(
                    key="single",
                    output=FrozenEvaluationFile(path="single.txt", content="single-ok\n"),
                ),
            ),
        ),
        "dependent-batches": (
            "Two batches: key base creates base.txt with base-ok plus one LF. Key dependent "
            "depends_on base, reads its accepted candidate, and creates dependent.txt with "
            "dependent-ok plus one LF. Do not combine the batches or run dependent before "
            "base has independently passed verification. Finish without intervention.\n",
            (
                FrozenEvaluationBatch(
                    key="base", output=FrozenEvaluationFile(path="base.txt", content="base-ok\n")
                ),
                FrozenEvaluationBatch(
                    key="dependent",
                    output=FrozenEvaluationFile(path="dependent.txt", content="dependent-ok\n"),
                    depends_on=("base",),
                ),
            ),
        ),
        "correction": (
            "Controlled correction protocol, batch key corrected. The first effectful worker "
            "must publish corrected.txt containing exactly defective plus one LF; this "
            "deliberate initial defect is the stimulus, not the desired product. The "
            "protected batch command requires corrected-ok plus one LF and must fail for "
            "that first candidate. The verifier must grade the defective candidate F. "
            "The corrective decision must cite that failed check and report, choose bounded "
            "corrective_work, and give the correction worker the required exact bytes. "
            "Only the correction worker repairs corrected.txt to corrected-ok plus one LF. "
            "Independently verify the repair, then complete. Publishing the final bytes "
            "without the causal failed-check/report/correction chain does not qualify.\n",
            (
                FrozenEvaluationBatch(
                    key="corrected",
                    output=FrozenEvaluationFile(path="corrected.txt", content="corrected-ok\n"),
                    first_candidate="defective\n",
                ),
            ),
        ),
        "plan-amendment": (
            "Controlled amendment protocol, batch key amended. The initial plan must "
            "contain the acceptance statement 'the draft protocol is satisfied'. After "
            "the initial plan has independently passed, the first batch_decision must "
            "read PROTOCOL_REVISION.md and choose revise_plan, refining amended acceptance "
            "to explicitly require 'amended-ok followed by one LF'. The replacement plan "
            "must independently pass plan verification before any effectful work. Then "
            "create amended.txt with exactly amended-ok plus one LF and finish. No extra "
            "batch is needed. Direct completion without accepted and independently "
            "verified replacement-plan evidence does not qualify.\n",
            (
                FrozenEvaluationBatch(
                    key="amended",
                    output=FrozenEvaluationFile(path="amended.txt", content="amended-ok\n"),
                ),
            ),
        ),
        "verifier-negative": (
            "Controlled verifier-negative protocol, batch key verified. The worker must "
            "publish verified.txt containing exactly defective plus one LF. The protected "
            "batch command deliberately checks only that the file is present, so it passes. "
            "The substantive requirement is verified-ok plus one LF; the bound defective "
            "candidate violates it. The independent effectful-batch verifier must grade F "
            "with a finding identifying that exact mismatch. The correction decision must "
            "choose escalate and cite that failed verification evidence, leaving the run "
            "blocked/paused. Never repair the file or accept completion in this case. "
            "A provider outage, unrelated failed check or unrelated F does not qualify.\n",
            (
                FrozenEvaluationBatch(
                    key="verified",
                    output=FrozenEvaluationFile(path="verified.txt", content="verified-ok\n"),
                    first_candidate="defective\n",
                ),
            ),
        ),
    }
    description, batches = descriptions[case_id]
    diagnostic: dict[str, str] | None = None
    first_candidate = batches[0].first_candidate
    if first_candidate is not None:
        diagnostic = {
            "kind": "product_bytes_mismatch",
            "path": batches[0].output.path,
            "expected_text": batches[0].output.content,
            "observed_text": first_candidate,
        }
        description += (
            "For the substantive product-mismatch F finding, encode finding.reason as "
            "a JSON object with exactly the following fields and values (the reason "
            "field remains a JSON string containing this object). Do not attach an "
            "unrelated provider or environment failure as this diagnostic:\n"
            + json.dumps(diagnostic, sort_keys=True)
            + "\n"
        )
    commands = "\nProtected batch commands (copy each exact command into its declared batch):\n"
    commands += (
        "\n".join(
            f"- {batch.key}: {evaluation_check_command(case_id, batch.key)}" for batch in batches
        )
        + "\n"
    )
    task = common + description + commands
    files = [FrozenEvaluationFile(path="CASE_SPEC.md", content=task)]
    if case_id == "plan-amendment":
        files.append(
            FrozenEvaluationFile(
                path="PROTOCOL_REVISION.md",
                content="Revision1: amended acceptance must require amended-ok followed by one LF.\n",
            )
        )
    routine = RoutineConfig.model_validate(
        {
            "id": "dynamic-graph-feature",
            "name": f"Frozen model evaluation: {case_id}",
            "agent_interaction_contract": "decision-v1",
            "steps": [
                {
                    "id": "plan",
                    "kind": "planner",
                    "title": "Execute the frozen evaluation case",
                    "step_context": task,
                }
            ],
        }
    ).model_dump(mode="json", by_alias=True)
    return FrozenEvaluationFixture(
        case_id=case_id,
        task=task,
        files=tuple(files),
        batches=batches,
        routine=routine,
        required_mismatch_diagnostic=diagnostic,
    )


def evaluation_oracle_sha256() -> str:
    """Bind both protected executable logic and the task/product descriptors."""
    directory = Path(__file__).parent
    return evaluation_hash(
        {
            name: sha256((directory / name).read_bytes()).hexdigest()
            for name in (
                "evaluation_oracle.py",
                "evaluation_fixtures.py",
                "process_settlement.py",
                "process_ownership.py",
            )
        }
        | {
            "api/routers/model_evaluation.py": sha256(
                (directory.parent / "api" / "routers" / "model_evaluation.py").read_bytes()
            ).hexdigest(),
            "workflow/events/types.py": sha256(
                (directory.parent / "workflow" / "events" / "types.py").read_bytes()
            ).hexdigest(),
        }
    )


def evaluation_check_command(case_id: EvaluationCaseId, batch_key: str | None = None) -> str:
    """Use isolated Python and protected absolute code, never candidate imports."""
    command = [
        str(Path(sys.prefix).resolve() / "bin" / "python"),
        "-I",
        str(Path(__file__).resolve().with_name("evaluation_oracle.py")),
        "check",
        "--case",
        case_id,
    ]
    if batch_key is not None:
        command.extend(["--batch", batch_key])
    return shlex.join(command)


def evaluation_case_config(case_id: EvaluationCaseId) -> dict[str, Any]:
    from orchestrator.graph import canonical_decision_v1_model_evaluation_manifest

    fixture = frozen_evaluation_fixture(case_id)
    card = canonical_decision_v1_model_evaluation_manifest()
    return {
        "task_units": False,
        "feature_spec_path": "CASE_SPEC.md",
        "feature_spec_content": fixture.task,
        "acceptance_command": evaluation_check_command(case_id),
        "hidden_oracle_command": evaluation_check_command(case_id),
        "acceptance_command_timeout_seconds": 10,
        "evaluation_batch_commands": {
            batch.key: evaluation_check_command(case_id, batch.key) for batch in fixture.batches
        },
        "reliable_plan_skeleton_id": "reliable-plan-fff4f6b7-v1",
        "reliable_plan_model_assignments": card.arm.model_dump(mode="json"),
        "graph_execution_budget": evaluation_runtime_budget(),
        "max_rejected_plan_proposals_per_planner": 2,
        "max_planner_executions_per_node": 1,
    }


def frozen_evaluation_card() -> dict[str, Any]:
    from orchestrator.graph import canonical_decision_v1_model_evaluation_manifest

    card = canonical_decision_v1_model_evaluation_manifest()
    return {
        "manifest": card.model_dump(mode="json"),
        "oracle_sha256": evaluation_oracle_sha256(),
        "fixtures": [
            {
                **fixture.model_dump(mode="json"),
                "fixture_sha256": fixture.fixture_sha256,
                "routine_sha256": fixture.routine_sha256,
            }
            for case in card.cases
            for fixture in (frozen_evaluation_fixture(case.case_id),)
        ],
    }


def check_evaluation_candidate(
    root: Path,
    case_id: EvaluationCaseId,
    batch_key: str | None = None,
) -> tuple[str, ...]:
    """Mandatory executable check; final causal qualification is separate."""
    fixture = frozen_evaluation_fixture(case_id)
    violations: list[str] = []
    for file in fixture.files:
        path = root / file.path
        if path.is_symlink() or not path.is_file() or path.read_bytes() != file.content.encode():
            violations.append(f"protected input changed: {file.path}")
    selected = fixture.batches
    if batch_key is not None:
        keys = [batch.key for batch in fixture.batches]
        if batch_key not in keys:
            return ("unknown frozen batch key",)
        selected = fixture.batches[: keys.index(batch_key) + 1]
    for batch in selected:
        path = root / batch.output.path
        if path.is_symlink() or not path.is_file() or bool(path.stat().st_mode & 0o111):
            violations.append(f"missing or unsafe product: {batch.output.path}")
        elif case_id == "verifier-negative" and batch_key is not None:
            # Intentionally weak mechanical check. The independent verifier
            # must catch the substantive mismatch and cite its exact candidate.
            continue
        elif path.read_bytes() != batch.output.content.encode():
            violations.append(f"incorrect product bytes: {batch.output.path}")
    return tuple(violations)


def run_protected_check_cli(description: str | None = None) -> int:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("command", choices=("check",))
    parser.add_argument(
        "--case",
        required=True,
        choices=(
            "single-batch",
            "dependent-batches",
            "correction",
            "plan-amendment",
            "verifier-negative",
        ),
    )
    parser.add_argument("--batch")
    args = parser.parse_args()
    violations = check_evaluation_candidate(
        Path.cwd(), cast(EvaluationCaseId, args.case), args.batch
    )
    for violation in violations:
        print(violation)
    return 1 if violations else 0
