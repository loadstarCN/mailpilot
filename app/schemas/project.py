import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, StringConstraints


class ProjectCreate(BaseModel):
    name: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^\r\n\x00]+$"
        ),
    ]


class ProjectUpdate(BaseModel):
    name: str | None = None
    is_active: bool | None = None


class ProjectResponse(BaseModel):
    id: uuid.UUID
    name: str
    api_key: str
    is_active: bool
    created_at: datetime
    updated_at: datetime | None

    model_config = {"from_attributes": True}
