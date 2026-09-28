"""Integration tests for graph CLI approvals."""

from typing import Any

from click.testing import CliRunner
from fastapi import FastAPI
from httpx import ASGITransport

from orchestrator.cli.approve import _graph_approval_payload
from orchestrator.cli.main import cli


def test_graph_approval_payload_is_typed() -> None:
    assert _graph_approval_payload(
        node_id="gate-1",
        expected_graph_position=4,
        approved=False,
        decider_id="alice",
        reason="Needs correction.",
    ) == {
        "decision_type": "approval",
        "node_id": "gate-1",
        "expected_graph_position": 4,
        "decision": "rejected",
        "decider": {"kind": "human", "id": "alice", "role": "operator"},
        "reason": "Needs correction.",
    }


def _approval_app() -> tuple[FastAPI, list[dict[str, Any]], list[str]]:
    app = FastAPI()
    submissions: list[dict[str, Any]] = []
    requests: list[str] = []

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: str) -> dict[str, str]:
        requests.append(f"run:{run_id}")
        return {"id": run_id, "execution_mode": "graph"}

    @app.get("/api/runs/{run_id}/graph/decisions")
    async def get_graph_decisions(run_id: str) -> dict[str, Any]:
        requests.append(f"graph:{run_id}")
        return {
            "run_id": run_id,
            "event_count": 1,
            "graph_position": 4,
            "pending_gates": [
                {
                    "node_id": "gate-1",
                    "gate_type": "human_approval",
                    "prompt": "Approve verified candidate?",
                },
                {
                    "node_id": "authority-1",
                    "gate_type": "authority_request",
                    "prompt": "Grant write access?",
                },
            ],
            "appeals": [],
            "review": {"ready": False, "blockers": []},
        }

    @app.post("/api/runs/{run_id}/graph/decisions")
    async def post_graph_decision(run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        requests.append(f"graph-post:{run_id}")
        submissions.append(payload)
        return {"run_id": run_id, "graph_position": 2, "events": [], "decision_view": {}}

    return app, submissions, requests


def test_graph_run_discovers_and_rejects_pending_human_gate() -> None:
    app, submissions, requests = _approval_app()

    result = CliRunner().invoke(
        cli,
        ["runs", "approve", "graph-run", "--url", "http://test"],
        input="n\nalice\nNeeds correction.\n",
        obj={"http_transport": ASGITransport(app=app)},
    )

    assert result.exit_code == 0, result.output
    assert submissions == [
        {
            "decision_type": "approval",
            "node_id": "gate-1",
            "expected_graph_position": 4,
            "decision": "rejected",
            "decider": {"kind": "human", "id": "alice", "role": "operator"},
            "reason": "Needs correction.",
        }
    ]
    assert requests == ["run:graph-run", "graph:graph-run", "graph-post:graph-run"]


def test_graph_run_approves_pending_human_gate() -> None:
    app, submissions, _requests = _approval_app()

    result = CliRunner().invoke(
        cli,
        ["runs", "approve", "graph-run", "--url", "http://test"],
        input="y\nalice\nReviewed output.\n",
        obj={"http_transport": ASGITransport(app=app)},
    )

    assert result.exit_code == 0, result.output
    assert submissions[0]["decision"] == "approved"
    assert submissions[0]["reason"] == "Reviewed output."
