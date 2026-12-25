"""Mandatory evidence that cannot be shown to an agent stops the run before it starts one."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.integration.prepared_journeys import program_app
from tests.unit.delivery_stories import ALWAYS_PASS
from tests.unit.graph_program_harness import routine_source

pytestmark = [pytest.mark.graph_qualification, pytest.mark.timeout(180)]


async def test_unrenderable_mandatory_program_input_spends_no_start(tmp_path: Path) -> None:
    async def play(*_args: Any) -> None:
        raise AssertionError("no agent may start")

    # 6,500 UTF-8 bytes, but 39,000 characters as a required JSON section.
    async with program_app(
        tmp_path,
        play,
        routine_source("feature-delivery"),
        ALWAYS_PASS,
        specification="\x7f" * 6500,
    ) as app:
        await app.create()
        run = await app.finish()
        assert not app.harness.factory.execution_contexts
        assert not any(
            event.payload.get("trigger") == "runtime_start_acknowledged"
            for event in await app.events()
        )
        assert "required program input" in str(run["last_error"])
