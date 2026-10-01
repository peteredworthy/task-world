"""Shared validated policy for an opt-in durable runner-start allowance."""

from typing import Annotated
from pydantic import Field, StrictInt

RunnerStartLimit = Annotated[StrictInt, Field(ge=1, le=16)]
