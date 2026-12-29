"""One machine's problem with one object store, as ``GET /v1/object_store_health`` lists it."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from primer.model.common import Identifiable

ObjectStoreProblem = Literal["unusable", "started_empty", "not_on_a_volume"]


class ObjectStoreHealth(Identifiable):
    """A row, so that every server sees what every other one found. Its id is ``<store_id>:<host>:<problem>``."""

    store_id: str = Field(..., description="Id of the object store provider.")
    host: str = Field(..., description="Host name of the machine that has the problem.")
    problem: ObjectStoreProblem = Field(
        ...,
        description=(
            "'unusable': the machine cannot use the store. 'started_empty': its folder was gone, so an empty one was started. "
            "'not_on_a_volume': its folder is on the container's own disk."
        ),
    )
    detail: str = Field(..., description="What is wrong and what to do about it.")
    checked_at: datetime = Field(..., description="When the machine last found it so.")
