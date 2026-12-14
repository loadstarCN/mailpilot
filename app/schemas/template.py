import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, Field, StringConstraints, field_validator

from ..email_renderer.render import MAX_BODY, MAX_SUBJECT, validate_source, validate_variables

Name = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^/\x00\r\n]+$"
    ),
]
Subject = Annotated[str, Field(min_length=1, max_length=MAX_SUBJECT, pattern=r"^[^\r\n\x00]+$")]


class TemplateUpdate(BaseModel):
    subject: Subject | None = None
    body_html: str | None = Field(None, min_length=1, max_length=MAX_BODY)
    body_text: str | None = Field(None, max_length=MAX_BODY)
    variables: list[dict[str, Any]] | None = None
    description: str | None = Field(None, max_length=MAX_BODY, pattern=r"^[^\x00]*$")
    is_active: bool | None = None

    @field_validator("variables")
    @classmethod
    def validate_metadata(cls, value):
        if value is not None:
            validate_variables(value)
        return value

    @field_validator("subject", "body_text", "body_html")
    @classmethod
    def validate_content(cls, value, info):
        if value is not None:
            if not value.strip() and info.field_name != "body_text":
                raise ValueError("主题或 HTML 内容不能为空")
            validate_source(value, html=info.field_name == "body_html")
        return value


class TemplateCreate(TemplateUpdate):
    name: Name
    subject: Subject
    body_html: str = Field(min_length=1, max_length=MAX_BODY)
    is_active: bool = True


class TemplateResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    subject: str
    body_html: str
    body_text: str | None
    variables: list | None
    description: str | None
    is_active: bool
    created_at: datetime
    updated_at: datetime | None

    model_config = {"from_attributes": True}


class TemplatePreviewRequest(BaseModel):
    variables: dict = Field(default_factory=dict)


class TemplatePreviewResponse(BaseModel):
    subject: str
    body_html: str
    body_text: str | None
