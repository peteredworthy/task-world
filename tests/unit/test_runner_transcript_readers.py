"""What the Claude sub-agent and Codex transcript readers keep from recorded output."""

import json
from pathlib import Path
from typing import Any

import pytest

from orchestrator.runners import CodexStreamParser, load_sub_agents, parse_reset_time
from orchestrator.state.models import ActionLogEntry


def _write_transcript(directory: Path, agent_id: str, lines: list[Any]) -> None:
    text = "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines)
    (directory / f"{agent_id}.jsonl").write_text(text + "\n")


def _assistant(message_id: str, block: dict[str, Any], **usage: int) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {"id": message_id, "model": "known", "usage": usage, "content": [block]},
    }


def _tool_result(tool_use_id: str, content: Any, **extra: Any) -> dict[str, Any]:
    block = {"type": "tool_result", "tool_use_id": tool_use_id, "content": content, **extra}
    return {"type": "user", "message": {"content": [block]}}


def test_sub_agent_transcript_keeps_calls_results_and_each_turn_once(tmp_path: Path) -> None:
    directory = tmp_path / "-repo" / "session" / "subagents"
    directory.mkdir(parents=True)
    (directory / "a.meta.json").write_text(
        json.dumps({"agentType": "Explore", "description": "look around"})
    )
    read = {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/a.py"}}
    _write_transcript(
        directory,
        "a",
        [
            _assistant("m1", {"type": "text", "text": "Looking"}, input_tokens=10, output_tokens=2),
            # A second block of the same API call repeats its usage.
            _assistant("m1", read, input_tokens=10, output_tokens=2),
            "{ cut off",
            "[]",
            {"type": "user", "message": {"content": "a plain prompt"}},
            _tool_result("t1", "contents"),
            _tool_result(
                "t2",
                [{"type": "text", "text": "one"}, {"type": "image"}, {"type": "text", "text": "2"}],
                is_error=True,
            ),
            _tool_result("t3", "x" * 100_000),
            _assistant("m2", {"type": "text", "text": "Done"}, input_tokens=5, output_tokens=1),
        ],
    )
    (directory / "b.meta.json").write_text("not json")
    _write_transcript(directory, "b", [])

    agents = load_sub_agents("/repo", "session", projects_dir=tmp_path)

    assert [(agent.agent_id, agent.subagent_type) for agent in agents] == [
        ("a", "Explore"),
        ("b", ""),
    ]
    agent = agents[0]
    assert (agent.description, agent.model) == ("look around", "known")
    assert (agent.gen_ai_usage_input_tokens, agent.gen_ai_usage_output_tokens) == (15, 3)
    assert [entry.sequence_num for entry in agent.entries] == [1, 2, 3, 4, 5, 6]
    assert [entry.text for entry in agent.entries if entry.text] == ["Looking", "Done"]
    (call,) = [entry.tool_use for entry in agent.entries if entry.tool_use]
    assert (call.tool_use_id, call.tool_name) == ("t1", "Read")
    assert call.arguments == {"file_path": "/a.py"}
    plain, parts, long = [entry.tool_result for entry in agent.entries if entry.tool_result]
    assert (plain.tool_use_id, plain.output, plain.success) == ("t1", "contents", True)
    assert (parts.tool_use_id, parts.output, parts.success) == ("t2", "one\n2", False)
    assert long.output_length == 100_000
    assert len(long.output) < 10_000
    assert agents[1].entries == []


def test_sub_agents_of_an_unknown_session_are_none(tmp_path: Path) -> None:
    assert load_sub_agents("/repo", "missing", projects_dir=tmp_path) == []
    assert load_sub_agents("/repo", "", projects_dir=tmp_path) == []


def _codex_item(item: dict[str, Any]) -> list[ActionLogEntry]:
    parser = CodexStreamParser()
    parser.parse_line(json.dumps({"type": "item.completed", "item": item}))
    return parser.finalize().entries


@pytest.mark.parametrize(
    ("item", "name", "arguments", "result"),
    [
        (
            {
                "type": "mcpToolCall",
                "tool": "lookup",
                "arguments": {"key": "a"},
                "status": "completed",
                "contentItems": [{"text": "first"}, {"text": " "}, "noise", {"text": "second"}],
            },
            "lookup",
            {"key": "a"},
            ("first\nsecond", True),
        ),
        (
            {
                "type": "dynamicToolCall",
                "tool": "submit",
                "arguments": "not a mapping",
                "status": "completed",
                "success": False,
                "contentItems": [{"text": "refused"}],
            },
            "submit",
            {},
            ("refused", False),
        ),
        (
            {"type": "tool_call", "status": "failed", "contentItems": [{"text": "broke"}]},
            "tool_call",
            {},
            ("broke", False),
        ),
        ({"type": "mcp_tool_call", "tool": "quiet", "status": "completed"}, "quiet", {}, None),
        (
            {
                "type": "command_execution",
                "command": "false",
                "status": "completed",
                "exit_code": 1,
                "aggregated_output": "no",
            },
            "bash",
            {"command": "false"},
            ("no", False),
        ),
    ],
    ids=["text-parts", "explicit-failure", "failed-status", "no-output", "exit-code-wins"],
)
def test_codex_completed_tool_item_becomes_a_call_and_its_result(
    item: dict[str, Any],
    name: str,
    arguments: dict[str, Any],
    result: tuple[str, bool] | None,
) -> None:
    entries = _codex_item({"id": "item-1", **item})
    call = entries[0].tool_use
    assert call is not None
    assert (call.tool_use_id, call.tool_name, call.arguments) == ("item-1", name, arguments)
    results = [entry.tool_result for entry in entries[1:] if entry.tool_result]
    assert [(r.tool_use_id, r.output, r.success) for r in results] == (
        [("item-1", *result)] if result else []
    )


@pytest.mark.parametrize(
    ("item", "text"),
    [
        ({"type": "agent_message", "content": ["one", " ", "two"]}, "one\ntwo"),
        ({"type": "agent_message", "text": "  "}, None),
        ({"type": "reasoning", "summary": ["think", "twice"]}, "think\ntwice"),
        ({"type": "reasoning"}, None),
        ({"type": "unknown", "text": "ignored"}, None),
    ],
)
def test_codex_completed_text_item_falls_back_to_its_parts(
    item: dict[str, Any], text: str | None
) -> None:
    assert [entry.text for entry in _codex_item(item)] == ([text] if text else [])


def test_unreadable_rate_limit_reset_time_is_unknown() -> None:
    assert parse_reset_time("whenever", "UTC") is None
