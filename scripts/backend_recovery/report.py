"""Content-bound recovery reports. Open work and skipped cases never pass release."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .workspace import (
    MANIFEST,
    ROOT,
    GradingError,
    digest,
    require_grade,
    verified_inputs,
)

PROOF_CASES = {
    "general-runner": ("D1", "D2"),
    "feature-delivery": ("E1", "E2", "E3"),
    "correctness": ("E2",),
    "reliability": ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "E3"),
    "architecture": ("C1", "C6", "G2", "G6"),
}
PROOFS = tuple(PROOF_CASES)
CASES = (
    "T0",
    *(
        f"{key}{i}"
        for key, n in (("L", 5), ("D", 4), ("C", 6), ("G", 6), ("R", 7), ("E", 4))
        for i in range(1, n + 1)
    ),
    *PROOFS,
)
CONTROLS = (
    "tests/integration/test_graph_default_carrier.py::test_graph_run_observability_parity_through_run_apis",
    "tests/integration/test_graph_decision_unit_product_path.py::test_decision_unit_revision_releases_successor_with_accepted_evidence",
)
Mode = Literal["deterministic", "scripted", "transport", "real"]


class ProofError(ValueError):
    """Evidence is missing, stale or cannot support the claim."""


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Identity(_Strict):
    revision: str
    fixture_sha256: str
    definition_sha256: str


class Case(Identity):
    result: Literal["passed", "failed", "open", "skipped"] = "open"
    mode: Mode | None = None
    command: list[str] = Field(default_factory=list)
    evidence_path: str | None = None
    evidence_sha256: str | None = None
    failure: str | None = "not run"


class Report(_Strict):
    version: Literal[1] = 1
    cases: dict[str, Case]


def _hash_paths(paths: list[Path]) -> str:
    state = hashlib.sha256()
    for path in sorted(paths):
        state.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
        state.update(hashlib.sha256(path.read_bytes()).digest())
    return state.hexdigest()


def identity() -> Identity:
    """Include uncommitted edits, without using Git in the operator checkout."""
    verified_inputs()
    definitions = [p for p in (ROOT / "routines").rglob("*") if p.suffix in (".yaml", ".yml")]
    sources = [
        p
        for folder in ("src/orchestrator", "scripts/backend_recovery", "tests")
        for p in (ROOT / folder).rglob("*.py")
    ]
    sources.extend((ROOT / "tests/fixtures/backend_recovery/solution").rglob("*.txt"))
    sources += [
        ROOT / file
        for file in (
            "pyproject.toml",
            "uv.lock",
            "Makefile",
            "docs/plans/backend-recovery/acceptance.md",
            "docs/plans/backend-recovery/design.md",
        )
    ]
    return Identity(
        revision=_hash_paths(sources + definitions),
        fixture_sha256=digest(MANIFEST.read_bytes()),
        definition_sha256=_hash_paths(definitions),
    )


def _write(path: Path, report: Report) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(report.model_dump_json(indent=2) + "\n")
    temporary.replace(path)


def begin_report(directory: Path, *, current: Identity | None = None) -> Path:
    directory.mkdir(exist_ok=True, parents=True)
    report = directory / "report.json"
    current = current or identity()
    report.touch(exist_ok=False)
    _write(report, Report(cases={key: Case(**current.model_dump()) for key in CASES}))
    return report


def _load(path: Path) -> Report:
    try:
        report = Report.model_validate_json(path.read_bytes())
    except (OSError, ValidationError) as exc:
        raise ProofError(f"missing or invalid report: {path}") from exc
    if set(CASES) != report.cases.keys():
        raise ProofError("missing or unexpected release cases")
    return report


def record_result(
    report: Path,
    case: str,
    *,
    command: list[str],
    mode: Mode,
    evidence: dict[str, Any],
    failure: str | None = None,
    current: Identity | None = None,
) -> Path:
    """Keep every original artifact. A subsequent attempt may supersede the report pointer."""
    data = _load(report)
    current = current or identity()
    if case not in CASES or data.cases[case].revision != current.revision:
        raise ProofError(f"{case}: unknown case or stale report")
    receipt = {
        **current.model_dump(),
        "command": command,
        "mode": mode,
        "result": "passed" if failure is None else "failed",
        "failure": failure,
    }
    payload = (
        json.dumps({"case": case, **receipt, "evidence": evidence}, indent=2, allow_nan=False)
        + "\n"
    )
    sha = digest(payload.encode())
    artifact = report.with_name(f"{case}-{sha}.json")
    if artifact.exists():
        if artifact.read_text() != payload:
            raise ProofError(f"{case}: existing artifact changed")
    else:
        with artifact.open("x") as out:
            out.write(payload)
    data.cases[case] = Case(**receipt, evidence_path=artifact.name, evidence_sha256=sha)
    _write(report, data)
    return artifact


def _require_delivery(evidence: dict[str, Any]) -> None:
    """The graph verdict and the independent product verdict must cover the same commit."""
    try:
        grade = evidence["grade"]
        receipt = evidence["finalization"]
        result = evidence["result"]
        branch = evidence["branch_status"]
        if (
            evidence.get("failure") is not None
            or result["outstanding_count"] != 0
            or result["contract"] != "audit"
            or result["content"]["verdict"] != "passed"
            or sorted(result["content"]["evidence"]) != sorted(result["sources"])
            or not result["content"]["coverage"]
            or branch["run_branch"] != receipt["branch"]
            or branch["final_commit"] != receipt["commit"]
            or branch["accepted_tree"] != receipt["tree"]
            or receipt["branch"] != "orchestrator/run-" + evidence["run_id"]
            or evidence["accepted"][-1]["chain"][-1]["tree_sha"] != receipt["tree"]
            or any(evidence["leases"][k] != 0 for k in ("active", "suspended", "expired"))
            or any(evidence["scheduler"].values())
            or evidence["counts"]["failed_nodes"] != 0
            or evidence["cold_result"] is not True
            or not {
                "created",
                "durable_metadata",
                "atomic_quota",
                "move_copy_trash_retention_search",
            }.issubset(grade["restart"]["checks"])
            or evidence["status"] != "completed"
            or evidence["interventions"] != 0
            or any(evidence[k] != [] for k in ("owners", "queued", "outstanding"))
            or not all(receipt[k] and receipt[k] == grade[k] for k in ("branch", "commit", "tree"))
            or grade["passed"] is not True
        ):
            raise ProofError("incomplete or inconsistent delivery receipt")
        require_grade(grade)
    except (KeyError, TypeError, IndexError, GradingError) as exc:
        raise ProofError("missing or invalid delivery receipt") from exc


def _require_trial(attempt: dict[str, Any], mode: Mode, current: Identity) -> None:
    if attempt.get("mode") != mode:
        raise ProofError(f"required {mode} attempt")
    if attempt.get("identity") != current.model_dump():
        raise ProofError("stale feature trial")
    transport = attempt["transport"]
    if transport["mode"] != mode or transport["scripted"] is not (mode == "scripted"):
        raise ProofError("transport mode disagrees with trial")
    if mode == "real" and (
        not transport["model"]
        or transport["model"] == "loopback-scripted"
        or "loopback-scripted" in json.dumps(attempt["launch"])
        or not re.fullmatch("[0-9a-f]{64}", attempt["settings_sha256"])
    ):
        raise ProofError("missing real model transport receipts")
    _require_delivery(attempt)
    if (
        attempt["routine"] != "feature-delivery"
        or not attempt["run_id"]
        or not attempt["routine_sha"]
        or not attempt["launch"]
    ):
        raise ProofError("missing named public launch receipt")
    turns = transport["turns"]
    if (
        not turns
        or [t["turn_id"] for t in turns] != transport["turn_ids"]
        or len(set(transport["turn_ids"])) != len(turns)
        or len({t["execution_id"] for t in turns}) != len(turns)
        or any(not t["turn_id"] or not t["thread_id"] for t in turns)
        or sorted(t["turn_sha256"] for t in turns) != sorted(transport["prompt_sha256"])
        or sum(transport["starts"].values()) != len(turns)
    ):
        raise ProofError("inconsistent acknowledged turns")
    decisions = attempt["decisions"]
    if len(decisions) < 3 or len(decisions) != len(attempt["accepted"]):
        raise ProofError("two follow-up planning decisions required")
    work: list[str] = []
    previous_snapshot = "routine-snapshot"
    cumulative = {"routine-snapshot-record"}
    seen: set[str] = set()
    sources = {s["record_id"] for s in attempt["result"]["sources"].values()}
    for change, accepted in zip(decisions, attempt["accepted"], strict=True):
        key = accepted["work"]["key"]
        cited = set(change["observation_ids"])
        if (
            not (cited - seen)
            or len(cited) != len(change["observation_ids"])
            or not cumulative.issubset(cited)
            or not change["reason"]
            or not change["scheduled"]
            or key in work
            or any(accepted["work"][k] != v for k, v in change["scheduled"].items())
            or change["scheduled"]["key"] != key
            or change["before"] != work
            or change["after"] != [*work, key]
        ):
            raise ProofError("plan did not change on fresh evidence")
        seen.update(cited)
        for link in accepted["chain"]:
            if link["base_snapshot_id"] != previous_snapshot:
                raise ProofError("candidate history is disconnected")
            previous_snapshot = link["snapshot_id"]
        check = accepted["checks"]["acceptance"]
        ids = {accepted["review"], check["record_id"]}
        if (
            not accepted["chain"]
            or len(ids) != 2
            or seen & ids
            or check["status"] != "passed"
            or check["exit_code"] != 0
            or check["argv"] != attempt["public_check"]["argv"]
            or check["snapshot"] != previous_snapshot
        ):
            raise ProofError("missing accepted check or review")
        cumulative.update(ids)
        work.append(key)
    if not cumulative.issubset(sources):
        raise ProofError("audit did not cite every accepted review and check")


def _require_case(case: str, mode: Mode, facts: dict[str, Any], current: Identity) -> None:
    if case == "T0":
        baseline = facts["baseline"]
        tests = baseline["protected"]
        if (
            not baseline["tree"]
            or baseline["http"]["/api/files"] != 200
            or tests["errors"]
            or tests["skipped"]
            or tests["count"] != 56
            or sorted(tests["passed"] + list(tests["failed"]))
            != sorted(verified_inputs().declared_tests)
            or "test_existing_list_still_works" not in tests["passed"]
            or "404 == 200" not in tests["failed"]["test_overwrite_creates_one_version"]
            or sorted(facts["controls"]) != sorted(CONTROLS)
            or facts["typed"]["missing_check_rejected"] is not True
            or not all(facts["typed"][k] for k in ("commit", "tree", "final_check", "audit"))
        ):
            raise ProofError("missing baseline or control receipts")
    elif case == "E1":
        if mode != "scripted":
            raise ProofError("expected scripted trial receipt")
        _require_trial(facts, "scripted", current)
    elif case == "E2":
        _require_delivery(facts)
        if mode not in {"scripted", "real"}:
            raise ProofError("expected delivery trial receipt")
        _require_trial(facts, mode, current)
    elif case == "E3":
        attempts = facts["attempts"][-3:]
        if mode != "real" or len(attempts) != 3:
            raise ProofError("need three consecutive real deliveries")
        for attempt in attempts:
            _require_trial(attempt, "real", current)
        turns = [t for a in attempts for t in a["transport"]["turn_ids"]]
        if (
            len({a["run_id"] for a in attempts}) != 3
            or len(set(turns)) != len(turns)
            or len({a["finalization"]["commit"] for a in attempts}) != 3
            or len({a["transport"]["model"] for a in attempts}) != 1
            or len({a["settings_sha256"] for a in attempts}) != 1
        ):
            raise ProofError("need distinct runs on the same settings")
    elif case == "E4":
        if set(facts["captures"]) != {"test", "test-codex-e2e"}:
            raise ProofError("unexpected release checks")
        for target in ("test", "test-codex-e2e"):
            capture = facts["captures"][target]
            required = (
                {"test.xml", "test-graph-qualification.xml"}
                if target == "test"
                else {"test-codex-e2e.xml"}
            )
            if (
                facts["make " + target] != "passed"
                or capture["result"] != "passed"
                or capture["identity"] != facts["identity"]
                or capture["final_identity"] != facts["identity"]
                or capture["command"][:2] != ["make", target]
                or capture["exit_code"] != 0
                or not capture["tests"]
                or not required.issubset(capture["suites"])
                or (target == "test-codex-e2e" and capture["skipped"])
                or not all(
                    re.fullmatch("[0-9a-f]{64}", sha)
                    for sha in [capture["log_sha256"], *capture["suites"].values()]
                )
            ):
                raise ProofError("release checks incomplete")
    else:
        # The collector and release checker share the exact required test IDs.
        from .observe import OBSERVATIONS

        checks = facts["checks"]
        if not isinstance(checks, list) or not checks:
            raise ProofError("missing checks")
        if case in OBSERVATIONS:
            spec = OBSERVATIONS[case]
            if spec.gap or spec.mode != mode or {c["name"] for c in checks} != set(spec.tests):
                raise ProofError("incomplete case coverage")
        for check in checks:
            if (
                not isinstance(check, dict)
                or not check.get("name")
                or not re.fullmatch("[0-9a-f]{64}", check["run_id"])
                or check["expected"] != "passed"
                or check["observed"] != "passed"
            ):
                raise ProofError("missing or mismatched observation")


def verify_result(report: Path, case: str, *, current: Identity | None = None) -> None:
    rows = _load(report).cases
    current = current or identity()
    evidence = _verify(report, rows[case], case, current)
    if case in PROOFS:
        _require_proof_links(case, evidence, rows)
        for child in PROOF_CASES[case]:
            _verify(report, rows[child], child, current)


def _require_proof_links(case: str, evidence: dict[str, Any], rows: dict[str, Case]) -> None:
    links = {check["name"]: check["run_id"] for check in evidence["checks"]}
    if links != {child: rows[child].evidence_sha256 for child in PROOF_CASES[case]}:
        raise ProofError(f"{case}: missing or stale supporting case receipts")


def _verify(report: Path, row: Case, case: str, current: Identity) -> dict[str, Any]:
    if (
        row.result != "passed"
        or row.failure is not None
        or not row.command
        or row.mode is None
        or not row.evidence_path
        or not row.evidence_sha256
    ):
        raise ProofError(f"{case}: {row.failure or row.result}")
    if any(getattr(row, k) != v for k, v in current.model_dump().items()):
        raise ProofError(f"{case}: stale revision or fixture")
    expected = f"{case}-{row.evidence_sha256}.json"
    if row.evidence_path != expected or Path(expected).name != expected:
        raise ProofError(f"{case}: mismatched evidence path")
    try:
        path = report.with_name(expected)
        if path.is_symlink():
            raise ProofError(f"{case}: unexpected evidence link")
        content = path.read_bytes()
        if digest(content) != row.evidence_sha256:
            raise ProofError(f"{case}: altered receipt")
        artifact = json.loads(content)
        evidence = artifact.pop("evidence")
        if case not in {"T0", "E1", "E2", "E3"} and (
            evidence.get("identity") != current.model_dump() or evidence.get("mode") != row.mode
        ):
            raise ProofError(f"{case}: stale or mislabeled observation")
        if artifact != {
            "case": case,
            **row.model_dump(exclude={"evidence_path", "evidence_sha256"}),
        }:
            raise ProofError(f"{case}: result disagrees with artifact")
        _require_case(case, row.mode, evidence, current)
        return evidence
    except (OSError, KeyError, IndexError, TypeError, AttributeError, json.JSONDecodeError) as exc:
        raise ProofError(f"{case}: missing or invalid receipt") from exc


def verify_release(report: Path) -> None:
    from .observe import OBSERVATIONS

    data = _load(report)
    current = identity()
    facts = {case: _verify(report, data.cases[case], case, current) for case in CASES}
    for proof in PROOFS:
        _require_proof_links(proof, facts[proof], data.cases)
    suites = {
        sha for capture in facts["E4"]["captures"].values() for sha in capture["suites"].values()
    }
    for case in OBSERVATIONS:
        if any(check["run_id"] not in suites for check in facts[case]["checks"]):
            raise ProofError(f"{case}: observation does not originate in the release suites")
    baseline = facts["T0"]["baseline"]["tree"]
    for trial in (facts["E1"], facts["E2"], *facts["E3"]["attempts"][-3:]):
        if trial.get("baseline") != baseline:
            raise ProofError("feature trial has a different baseline")
