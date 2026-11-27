"""Codex 0.156.1 native usage survives the owned completion boundary.

Message fields follow locally generated app-server TypeScript bindings. Counts
are synthetic counterexample values; no paid inference or credentials are used.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestrator.config import ChecklistStatus
from orchestrator.runners import (
    CodexServerAgent,
    ExecutionContext,
    RealStdioTransport,
    RunnerExecutionCloseRequest,
    extract_metrics_and_usage,
    extract_token_usage_update,
    extract_turn_usage,
)


def native_usage(*, zero: bool = False) -> dict[str, Any]:
    counts = {
        "totalTokens": 140,
        "inputTokens": 100,
        "cachedInputTokens": 30,
        "cacheWriteInputTokens": 5,
        "outputTokens": 40,
        "reasoningOutputTokens": 10,
    }
    if zero:
        counts = dict.fromkeys(counts, 0)
    return {
        "method": "thread/tokenUsage/updated",
        "params": {
            "threadId": "native-thread",
            "turnId": "native-turn",
            # Intentionally last first: JSON member order has no semantics.
            "tokenUsage": {
                "last": dict.fromkeys(counts, 0),
                "total": counts,
                "modelContextWindow": 100000,
            },
        },
    }


async def noop_checklist(_id: str, _status: ChecklistStatus, _note: str | None) -> None:
    return None


async def noop_submit(_arguments: object = None) -> None:
    return None


class NativePeerAgent(CodexServerAgent):
    """Exercise the production pipe transport with a real scripted subprocess."""

    def __init__(
        self,
        directory: Path,
        *,
        terminal: str = "interrupted",
        zero: bool = False,
        report: bool = True,
        wait: bool = False,
        tail: bool = False,
    ) -> None:
        super().__init__(api_key=None, model="requested-model", _environ={})
        self.directory = directory
        self.processes: list[asyncio.subprocess.Process] = []
        self.terminal = terminal
        self.zero = zero
        self.report = report
        self.wait = wait
        self.tail = tail

    async def _spawn_transport(
        self, context: ExecutionContext, on_agent_metadata: Any
    ) -> tuple[RealStdioTransport, bool, Path]:
        terminal = {
            "method": "turn/completed",
            "params": {
                "threadId": "native-thread",
                "turn": {
                    "id": "native-turn",
                    "items": [],
                    "itemsView": "complete",
                    "status": self.terminal,
                    "error": None,
                    "startedAt": 1,
                    "completedAt": 2,
                    "durationMs": 1000,
                },
            },
        }
        tail = native_usage()
        tail["params"]["tokenUsage"]["total"]["inputTokens"] = 200
        tail["params"]["tokenUsage"]["total"]["totalTokens"] = 240
        foreign_thread = native_usage()
        foreign_thread["params"]["threadId"] = "another-thread"
        foreign_thread["params"]["tokenUsage"]["total"]["inputTokens"] = 999
        foreign_turn = native_usage()
        foreign_turn["params"]["turnId"] = "another-turn"
        foreign_turn["params"]["tokenUsage"]["total"]["inputTokens"] = 999
        post_terminal_tool = {
            "id": 99,
            "method": "item/tool/call",
            "params": {
                "threadId": "native-thread",
                "turnId": "native-turn",
                "tool": "submit",
                "arguments": {},
            },
        }
        # One flushed pipe write puts the complete terminal plus telemetry tail
        # in the real transport, independent of process scheduling.
        terminal_line = (
            repr(
                "\n".join(
                    json.dumps(frame)
                    for frame in (terminal, foreign_thread, foreign_turn, post_terminal_tool, tail)
                )
            )
            if self.tail
            else f"json.dumps({terminal!r})"
        )
        native_message = native_usage(zero=self.zero)
        native_counters = native_message["params"]["tokenUsage"]
        # Native generated field order is total then last; the pure extractor
        # counterexample separately proves JSON order cannot choose the totals.
        native_message["params"]["tokenUsage"] = {
            "total": native_counters["total"],
            "last": native_counters["last"],
            "modelContextWindow": native_counters["modelContextWindow"],
        }
        script = self.directory / "native-peer.py"
        script.write_text(
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    message=json.loads(line)\n"
            "    method=message.get('method')\n"
            "    if method=='initialize': result={}\n"
            "    elif method=='thread/start': result={'thread': {'id': 'native-thread'}, "
            "'model': 'resolved-native-model'}\n"
            "    elif method=='turn/start': result={'turn': {'id': 'native-turn'}}\n"
            "    elif method=='turn/interrupt':\n"
            f"        print(json.dumps({terminal!r}), flush=True)\n"
            "        continue\n"
            "    else: continue\n"
            "    print(json.dumps({'id':message['id'], 'result':result}), flush=True)\n"
            "    if method=='turn/start':\n"
            + (
                f"        print(json.dumps({native_message!r}), flush=True)\n"
                f"        print(json.dumps({native_message!r}), flush=True)\n"
                if self.report
                else ""
            )
            + (
                "        print(json.dumps({'id':41, 'method':'item/tool/call', 'params':"
                "{'threadId':'native-thread','turnId':'native-turn','tool':'submit',"
                "'arguments':{}}}), flush=True)\n"
                if self.terminal == "interrupted"
                else (
                    "        pass\n"
                    if self.wait
                    else f"        print({terminal_line}, flush=True)\n"
                )
            )
        )
        home = self.directory / "isolated-home"
        home.mkdir()
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(script),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.processes.append(proc)
        if on_agent_metadata is not None:
            await on_agent_metadata({"pid": proc.pid})
        return RealStdioTransport(proc), True, home


def context(directory: Path) -> ExecutionContext:
    return ExecutionContext(
        run_id="native-run",
        execution_id="native-execution",
        task_id="native-task",
        working_dir=str(directory),
        prompt="test",
        requirements=[],
    )


def test_native_usage_selects_total_and_preserves_inclusive_output() -> None:
    usage = extract_token_usage_update(native_usage())
    assert usage is not None
    assert usage["gen_ai_usage_input_tokens"] == 100
    assert usage["gen_ai_usage_output_tokens"] == 40
    assert usage["gen_ai_usage_cache_read_input_tokens"] == 30
    assert usage["gen_ai_usage_cache_creation_input_tokens"] == 5
    assert usage["gen_ai_usage_reasoning_output_tokens"] == 10


def test_native_terminal_without_usage_is_missing() -> None:
    assert (
        extract_turn_usage(
            {
                "method": "turn/completed",
                "params": {"turn": {"id": "native-turn", "status": "interrupted"}},
            }
        )
        == {}
    )


@pytest.mark.asyncio
async def test_real_native_owned_completion_retains_usage_and_resolved_model(
    tmp_path: Path,
) -> None:
    agent = NativePeerAgent(tmp_path)

    async def stage(_invocation: object = None) -> None:
        await agent.request_execution_close(
            RunnerExecutionCloseRequest(
                execution_id="native-execution",
                close_request_id="native-close",
                remaining_seconds=5,
            )
        )

    ctx = context(tmp_path)
    starts = []

    async def before_start() -> None:
        starts.append("one authorized turn")

    ctx.before_model_start = before_start
    result = await asyncio.wait_for(agent.execute(ctx, noop_checklist, stage), 5)
    assert starts == ["one authorized turn"]
    assert len(agent.processes) == 1
    assert result.completion_cause == "terminal_answer_completed"
    assert agent.processes[0].returncode is not None
    _, facts = extract_metrics_and_usage(result)
    assert len(facts) == 1
    assert facts[0].model == "resolved-native-model"
    assert facts[0].gen_ai_usage_input_tokens == 100
    assert facts[0].gen_ai_usage_output_tokens == 40
    assert facts[0].gen_ai_usage_cache_read_input_tokens == 30
    assert facts[0].gen_ai_usage_cache_creation_input_tokens == 5
    assert facts[0].gen_ai_usage_reasoning_output_tokens == 10
    assert facts[0].gen_ai_response_finish_reasons == ["cancelled"]


@pytest.mark.asyncio
async def test_native_reported_zero_and_absence_remain_distinct(tmp_path: Path) -> None:
    zero_dir = tmp_path / "zero"
    absent_dir = tmp_path / "absent"
    zero_dir.mkdir()
    absent_dir.mkdir()
    zero_agent = NativePeerAgent(zero_dir, terminal="completed", zero=True)
    absent_agent = NativePeerAgent(absent_dir, terminal="completed", report=False)
    zero_result = await zero_agent.execute(context(zero_dir), noop_checklist, noop_submit)
    absent_result = await absent_agent.execute(context(absent_dir), noop_checklist, noop_submit)
    _, zero_facts = extract_metrics_and_usage(zero_result)
    _, absent_facts = extract_metrics_and_usage(absent_result)
    assert len(zero_facts) == 1
    assert zero_facts[0].gen_ai_usage_input_tokens == 0
    assert zero_facts[0].gen_ai_usage_output_tokens == 0
    assert absent_facts == []
    assert zero_result.usage_reported is True
    assert absent_result.usage_reported is False


@pytest.mark.asyncio
async def test_native_error_publishes_usage_once_after_owned_process_exit(tmp_path: Path) -> None:
    from orchestrator.runners import AgentExecutionError

    agent = NativePeerAgent(tmp_path, terminal="failed")
    ctx = context(tmp_path)
    observed = []

    async def publish(result: Any) -> None:
        assert agent.processes[0].returncode is not None
        observed.append(extract_metrics_and_usage(result)[1])

    ctx.on_usage_finalized = publish
    with pytest.raises(AgentExecutionError, match="status: failed"):
        await agent.execute(ctx, noop_checklist, noop_submit)
    assert len(observed) == 1
    assert len(observed[0]) == 1
    assert observed[0][0].gen_ai_usage_input_tokens == 100
    assert observed[0][0].gen_ai_response_finish_reasons == ["error"]


@pytest.mark.asyncio
async def test_native_cancellation_joins_final_usage_publication_before_release(
    tmp_path: Path,
) -> None:
    agent = NativePeerAgent(tmp_path)
    ctx = context(tmp_path)
    submitted = asyncio.Event()
    publication_entered = asyncio.Event()
    release_publication = asyncio.Event()
    observed = []

    async def block_submit(_arguments: object = None) -> None:
        submitted.set()
        await asyncio.Event().wait()

    async def publish(result: Any) -> None:
        assert agent.processes[0].returncode is not None
        publication_entered.set()
        await release_publication.wait()
        observed.append(extract_metrics_and_usage(result)[1])

    ctx.on_usage_finalized = publish
    owned = asyncio.create_task(agent.execute(ctx, noop_checklist, block_submit))
    await asyncio.wait_for(submitted.wait(), 5)
    owned.cancel()
    await asyncio.wait_for(publication_entered.wait(), 5)
    owned.cancel()
    await asyncio.sleep(0)
    assert not owned.done()
    release_publication.set()
    with pytest.raises(asyncio.CancelledError):
        await owned
    assert len(observed) == 1
    assert observed[0][0].gen_ai_usage_input_tokens == 100
    assert observed[0][0].gen_ai_usage_output_tokens == 40


@pytest.mark.asyncio
async def test_real_owned_pipe_tail_usage_is_drained_without_tool_callbacks(tmp_path: Path) -> None:
    agent = NativePeerAgent(tmp_path, terminal="completed", tail=True)
    submissions = []

    async def submit(arguments: object = None) -> None:
        submissions.append(arguments)

    result = await agent.execute(context(tmp_path), noop_checklist, submit)
    _, facts = extract_metrics_and_usage(result)
    assert submissions == []
    assert agent.processes[0].returncode is not None
    assert len(facts) == 1
    assert facts[0].gen_ai_usage_input_tokens == 200
    assert facts[0].gen_ai_usage_output_tokens == 40
