import hashlib
import json
import pathlib
import sys

r = pathlib.Path.cwd()
files = sorted(
    set(
        str(p.relative_to(r))
        for base in [
            "src/orchestrator/graph_runtime",
            "src/orchestrator/runners",
            "src/orchestrator/graph",
            "src/orchestrator/api",
            "src/orchestrator/workflow",
        ]
        for p in (r / base).rglob("*.py")
    )
    | set(str(p.relative_to(r)) for p in (r / "tests").rglob("*decision*.py"))
    | {
        "tests/integration/test_codex_owned_process.py",
        "tests/integration/test_graph_runner_recovery_dispatch.py",
        "tests/integration/test_graph_general_rejection_redelivery.py",
        "tests/unit/test_general_submission_coordinator.py",
        "tests/unit/test_make_graph_runner.py",
    }
)
data = {
    "criteria_sha256": hashlib.sha256(
        (r / "docs/reviews/architecture-recovery-implementation/criteria-v5.md").read_bytes()
    ).hexdigest(),
    "files": {p: hashlib.sha256((r / p).read_bytes()).hexdigest() for p in files},
}
pathlib.Path(sys.argv[1]).write_text(json.dumps(data, indent=2) + "\n")
print("bound", len(files), "files", data["criteria_sha256"])
