"""Refusals of the successor probe and its replay that need no graph run."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from examples.recovery import replay_successor_probe as replay
from examples.recovery import successor_planner_probe as probe
from orchestrator.runners import (
    CodexDynamicToolReceipt,
    build_dynamic_tool_call_response,
    route_tool_call,
)


def test_paid_cli_requires_explicit_opt_in(tmp_path: Path) -> None:
    evidence_root = tmp_path / "must-not-exist"
    with pytest.raises(SystemExit, match="2"):
        probe.main(["paid", "--evidence-root", str(evidence_root)])
    assert not evidence_root.exists()


async def test_rejects_evidence_inside_disposable_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(ValueError, match="outside"):
        await probe.run_probe(workspace, workspace / "evidence")


def test_cli_rejects_timeout_above_cap(capsys: pytest.CaptureFixture[str]) -> None:
    result = probe.main(["deterministic", "--timeout-seconds", "181"])

    assert result == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["error_type"] == "ValueError"
    assert payload["error"] == "successor probe failed; inspect protected evidence if available"


def test_default_cli_serializes_unexpected_error_without_private_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def fail(*_args: object, **_kwargs: object) -> probe.SuccessorProbeEvidence:
        raise RuntimeError("private-token-must-not-escape")

    result = probe.main([], run_probe_fn=fail)

    assert result == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["error_type"] == "RuntimeError"
    assert payload["error"] == "successor probe failed; inspect protected evidence if available"
    assert "private-token" not in json.dumps(payload)


def _receipt(request: dict[str, Any], response: dict[str, Any]) -> CodexDynamicToolReceipt:
    request_json = json.dumps(request, sort_keys=True, separators=(",", ":"))
    response_json = json.dumps(response, sort_keys=True, separators=(",", ":"))
    return CodexDynamicToolReceipt(
        thread_id="thread-replay",
        turn_id="turn-replay",
        request_id=request["id"],
        request_sha256=f"sha256:{replay._sha256_bytes(request_json.encode())}",
        response_sha256=f"sha256:{replay._sha256_bytes(response_json.encode())}",
        request_size_bytes=len(request_json.encode()),
        response_size_bytes=len(response_json.encode()),
        request_response_complete=True,
        request=request_json,
        response=response_json,
    )


async def test_replay_pre_controller_normalization_uses_fresh_error_response() -> None:
    arguments = {"operation_key": "missing-patch-id"}
    request = {
        "jsonrpc": "2.0",
        "id": 77,
        "method": "item/tool/call",
        "params": {"tool": "construct_reliable_plan_region", "arguments": arguments},
    }

    async def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("normalization replay crossed the controller boundary")

    with pytest.raises(ValueError) as raised:
        await route_tool_call(
            "construct_reliable_plan_region",
            arguments,
            fail_if_called,
            fail_if_called,
            on_submit_graph_patch=fail_if_called,
            on_grade=fail_if_called,
            on_complete_recovery=fail_if_called,
        )
    response = build_dynamic_tool_call_response(77, success=False, output=str(raised.value))
    receipt = _receipt(request, response)

    replayed, correlated, non_replayable = await replay._replay_routing_failures(
        [receipt], set(), "successor-node"
    )
    assert (replayed, correlated, non_replayable) == (1, 0, 0)

    tampered_response = build_dynamic_tool_call_response(
        77, success=False, output="tampered expected response"
    )
    with pytest.raises(replay.ReplayProbeError, match="routing response mismatch"):
        await replay._replay_routing_failures(
            [_receipt(request, tampered_response)], set(), "successor-node"
        )


async def test_replay_blocks_uncorrelated_successful_controller_rejection() -> None:
    request = {
        "jsonrpc": "2.0",
        "id": 78,
        "method": "item/tool/call",
        "params": {
            "tool": "construct_reliable_plan_region",
            "arguments": {"patch_id": "missing-evidence", "base_graph_position": 12},
        },
    }
    response = build_dynamic_tool_call_response(
        78,
        success=True,
        output="graph patch missing-evidence rejected: graph_patch_rejected",
    )
    with pytest.raises(replay.ReplayProbeError, match="uncorrelated controller rejection"):
        await replay._replay_routing_failures(
            [_receipt(request, response)], set(), "successor-node"
        )
