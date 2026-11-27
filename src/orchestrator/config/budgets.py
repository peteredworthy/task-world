"""Shared strict policy for opt-in graph execution limits."""

from typing import Annotated
from pydantic import BaseModel, ConfigDict, Field, StrictInt

RunnerStartLimit = Annotated[StrictInt, Field(ge=1, le=16)]


class GraphExecutionBudget(BaseModel):
    """Evaluation ceilings; omitted optional limits preserve ordinary runs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_runner_starts: RunnerStartLimit
    max_rejected_answers: Annotated[StrictInt, Field(ge=1, le=32)] | None = None
    max_execution_rejected_answers: Annotated[StrictInt, Field(ge=1, le=2)] | None = None
    max_execution_wall_seconds: Annotated[StrictInt, Field(ge=1, le=180)] | None = None
    max_run_wall_seconds: Annotated[StrictInt, Field(ge=1, le=2880)] | None = None
    max_executions_per_node: Annotated[StrictInt, Field(ge=1, le=1)] | None = None
