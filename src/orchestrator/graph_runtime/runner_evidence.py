"""Publish private, content-addressed transport evidence and a journal receipt together."""

from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.artifacts import ArtifactStore
from orchestrator.db import commit_with_event_outbox, create_wired_event_store_v2
from orchestrator.graph import task_unit_member_ids_view, task_units_view
from orchestrator.runners import CodexCommandExecutionReceipt
from orchestrator.workflow import GraphRunnerEvidenceObserved

if TYPE_CHECKING:
    from orchestrator.graph_runtime.dispatch import GraphDispatchContext


class RunnerEvidenceRecorder:
    """Per-execution observer. These workflow facts never advance the DAG."""

    def __init__(
        self,
        context: "GraphDispatchContext",
        sessions: async_sessionmaker[AsyncSession],
        store: ArtifactStore,
        now: Callable[[], datetime],
    ) -> None:
        self._sessions = sessions
        self._store = store
        self._now = now
        unit_id = task_unit_member_ids_view(context.graph_projection).get(context.node_id)
        self._identity = {
            "run_id": context.run_id,
            "node_id": context.node_id,
            "execution_id": context.execution_id,
            "lease_id": context.lease_id,
            "unit_id": unit_id,
            "revision": (
                task_units_view(context.graph_projection)[unit_id].unit.revision
                if unit_id is not None
                else None
            ),
        }

    async def _publish(
        self,
        stage: str,
        content: bytes | None = None,
        companion: bytes | None = None,
        **facts: Any,
    ) -> None:
        async with self._store.publication():
            for name, data in (("artifact", content), ("companion", companion)):
                if data is not None:
                    facts[name] = await self._store.put(
                        data,
                        media_type="application/json" if stage == "callback" else "text/plain",
                        encoding="utf-8",
                    )
            event = GraphRunnerEvidenceObserved.model_validate(
                {
                    **self._identity,
                    "stage": stage,
                    "timestamp": self._now(),
                    **facts,
                }
            )
            async with self._sessions() as session:
                await create_wired_event_store_v2(session).append(event)
                await commit_with_event_outbox(session)

    async def packet(self, text: str) -> None:
        await self._publish("packet", text.encode())

    async def sent(self, thread_id: str, text: str) -> None:
        await self._publish("turn_sent", text.encode(), thread_id=thread_id)

    async def acknowledged(self, thread_id: str, turn_id: str) -> None:
        await self._publish("turn_acknowledged", thread_id=thread_id, turn_id=turn_id)

    async def command(self, receipt: CodexCommandExecutionReceipt, output: str) -> None:
        await self._publish(
            "command",
            receipt.command.encode(),
            output.encode(),
            thread_id=receipt.thread_id,
            turn_id=receipt.turn_id,
            item_id=receipt.item_id,
            exit_code=receipt.exit_code,
        )

    async def callback(
        self,
        thread_id: str,
        turn_id: str,
        request_id: int,
        tool: str,
        success: bool,
        request: bytes,
        response: bytes,
    ) -> None:
        await self._publish(
            "callback",
            request,
            response,
            thread_id=thread_id,
            turn_id=turn_id,
            request_id=request_id,
            tool=tool,
            success=success,
        )
