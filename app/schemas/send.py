import uuid
from datetime import datetime

from pydantic import AnyHttpUrl, BaseModel, EmailStr, Field, field_validator

from ..core.outbound import validate_webhook_url
from ..email_renderer.render import MAX_BODY
from .template import Name, Subject


class DeliveryOptions(BaseModel):
    to: list[EmailStr] = Field(min_length=1, max_length=50)
    cc: list[EmailStr] | None = Field(None, max_length=50)
    bcc: list[EmailStr] | None = Field(None, max_length=50)
    reply_to: EmailStr | None = None
    priority: int = Field(0, ge=0, le=100)
    max_retries: int = Field(3, ge=0, le=10)
    smtp_config: str | None = None
    webhook_url: AnyHttpUrl | None = None
    scheduled_at: datetime | None = None

    @field_validator("webhook_url")
    @classmethod
    def validate_webhook(cls, value):
        if value is not None:
            if len(str(value)) > 500:
                raise ValueError("回调地址最长 500 字符")
            validate_webhook_url(str(value))
        return value

    @field_validator("scheduled_at")
    @classmethod
    def validate_time(cls, value):
        if value is not None and value.utcoffset() is None:
            raise ValueError("定时发送时间必须包含时区")
        return value


class SendRequest(DeliveryOptions):
    subject: Subject
    body_html: str | None = Field(None, max_length=MAX_BODY)
    body_text: str | None = Field(None, max_length=MAX_BODY)

    @field_validator("subject")
    @classmethod
    def validate_subject(cls, value):
        if not value.strip():
            raise ValueError("主题不能为空")
        return value

    @field_validator("body_html", "body_text")
    @classmethod
    def validate_body(cls, value):
        if value is not None and ("\x00" in value or len(value.encode()) > MAX_BODY):
            raise ValueError("正文超过 512 KB 或包含无效字符")
        return value


class SendTemplateRequest(DeliveryOptions):
    template: Name
    variables: dict = Field(default_factory=dict)


class SendResponse(BaseModel):
    task_id: uuid.UUID
    status: str = "pending"
