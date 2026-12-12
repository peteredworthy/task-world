"""Run controls, grade a candidate, or check every required release observation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import mkdtemp, TemporaryDirectory
from xml.etree import ElementTree

from .control import inspect_control
from .report import (
    CASES,
    CONTROLS,
    ProofError,
    begin_report,
    record_result,
    verify_release,
    verify_result,
)
from .workspace import ROOT, GradingError, baseline, grade_commit, seed_repository


def _controls() -> dict[str, object]:
    with TemporaryDirectory(prefix="backend-controls-") as directory:
        xml = Path(directory) / "controls.xml"
        base = Path(directory) / "isolated"
        cmd = [
            "uv",
            "run",
            "pytest",
            "--run-slow",
            "-n",
            "0",
            "-q",
            "--timeout=180",
            "--tb=short",
            "--junitxml",
            str(xml),
            "--basetemp",
            str(base),
            *CONTROLS,
            "tests/unit/test_backend_recovery_report.py",
            "tests/integration/test_backend_recovery_workspace.py",
        ]
        subprocess.run(cmd, cwd=ROOT, check=True)
        cases = ElementTree.parse(xml).findall(".//testcase")
        names = [case.attrib["name"] for case in cases]
        if any(case.find("skipped") is not None for case in cases) or not all(
            name.split("::")[1] in names for name in CONTROLS
        ):
            raise ProofError("missing or skipped controls")
        (events,) = (
            path for path in base.glob("*/recorded-events.json") if not path.parent.is_symlink()
        )
        return {
            "baseline": baseline(),
            "controls": CONTROLS,
            "command": cmd,
            "tests": names,
            "typed": inspect_control(events),
        }


def _baseline(output: Path | None) -> None:
    if output is None:
        parent = ROOT / "tmp/backend-recovery"
        parent.mkdir(parents=True, exist_ok=True)
        output = Path(mkdtemp(prefix="controls-", dir=parent))
    report = begin_report(output)
    print(f"Report: {report}", flush=True)
    command = ["uv", "run", "python", "-m", "scripts.backend_recovery", *sys.argv[1:]]
    try:
        evidence = _controls()
    except (GradingError, ProofError, subprocess.SubprocessError) as exc:
        record_result(report, "T0", command=command, mode="scripted", evidence={}, failure=str(exc))
        raise
    record_result(report, "T0", command=command, mode="scripted", evidence=evidence)
    verify_result(report, "T0")
    print(f"Fixture and controls passed. {len(CASES) - 1} release cases remain open.")


def main() -> int:
    parser = argparse.ArgumentParser(prog="uv run python -m scripts.backend_recovery")
    commands = parser.add_subparsers(dest="action", required=True)
    quick = commands.add_parser("baseline", help="run isolated controls and create a report")
    quick.add_argument("--output", type=Path, help="new report directory")
    commands.add_parser("seed", help="create a new feature trial repository").add_argument(
        "target", type=Path
    )
    grade = commands.add_parser("grade", help="independently assess a disposable run branch")
    grade.add_argument("repository", type=Path)
    for key in ("branch", "tree", "commit"):
        grade.add_argument(f"--{key}", required=True)
    save = commands.add_parser("record", help="attach evidence to the current report")
    save.add_argument("report", type=Path)
    save.add_argument("case", choices=CASES)
    save.add_argument("evidence", type=Path)
    save.add_argument(
        "--mode", required=True, choices=("deterministic", "scripted", "transport", "real")
    )
    save.add_argument(
        "--command", required=True, help="exact invocation, recorded verbatim as argv"
    )
    save.add_argument("--failure")
    release = commands.add_parser(
        "check", help="require every proof and three consecutive real trials"
    )
    release.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "baseline":
            _baseline(args.output)
        elif args.action == "seed":
            print(seed_repository(args.target))
        elif args.action == "grade":
            report = grade_commit(
                args.repository, branch=args.branch, tree=args.tree, commit=args.commit
            )
            print(json.dumps(report, indent=2))
            return 0 if report["passed"] else 1
        elif args.action == "record":
            print(
                record_result(
                    args.report,
                    args.case,
                    command=shlex.split(args.command),
                    mode=args.mode,
                    evidence=json.loads(args.evidence.read_bytes()),
                    failure=args.failure,
                )
            )
            if args.failure is None:
                verify_result(args.report, args.case)
        else:
            verify_release(args.report)
            print("All required recovery proofs verified.")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Recovery check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
