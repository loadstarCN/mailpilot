import ipaddress
import re
import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, EmailStr, Field, field_validator

SmtpHost = Annotated[str, Field(min_length=1, max_length=255)]
Port = Annotated[int, Field(ge=1, le=65535)]
ShortName = Annotated[str, Field(max_length=100, pattern=r"^[^\r\n\x00]*$")]
Username = Annotated[str, Field(min_length=1, max_length=255, pattern=r"^[^\r\n\x00]+$")]
Hourly = Annotated[int, Field(ge=1, le=2_147_483_647)]


class SmtpConfigUpdate(BaseModel):
    name: ShortName | None = None
    host: SmtpHost | None = None
    port: Port | None = None
    username: Username | None = None
    password: str | None = Field(None, min_length=1, repr=False)
    use_tls: bool | None = None
    use_ssl: bool | None = None
    from_email: EmailStr | None = None
    from_name: ShortName | None = None
    max_per_hour: Hourly | None = None
    max_per_day: int | None = Field(None, ge=0, le=2_147_483_647)
    is_default: bool | None = None
    is_active: bool | None = None

    @field_validator("host")
    @classmethod
    def validate_host(cls, value):
        if value is None:
            return value
        if "%" in value:
            raise ValueError("SMTP 服务器地址无效")
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            pass
        name = value.encode("idna").decode("ascii").lower().rstrip(".")
        if len(name) > 253 or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in name.split(".")
        ):
            raise ValueError("SMTP 服务器地址无效")
        return name

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        # Fernet 密文经 base64 后必须能放入现有 VARCHAR(500)。
        if value is not None and (not value.strip() or len(value.encode()) > 303):
            raise ValueError("SMTP 密码不能为空且最多 303 字节")
        return value

    def changes(self):
        data = self.model_dump(exclude_unset=True)
        for key in ("name", "from_name"):
            if key in data and data[key] is None:
                data[key] = ""
        return data


class SmtpConfigCreate(SmtpConfigUpdate):
    host: SmtpHost
    port: Port = 587
    username: Username
    password: str = Field(min_length=1, repr=False)
    use_tls: bool = True
    use_ssl: bool = False
    from_email: EmailStr
    max_per_hour: Hourly = 100
    is_default: bool = False
    is_active: bool = True


class SmtpConfigResponse(BaseModel):
    id: uuid.UUID
    revision: int
    project_id: uuid.UUID
    name: str | None
    host: str
    port: int
    username: str
    use_tls: bool
    use_ssl: bool
    from_email: str
    from_name: str | None
    max_per_hour: int
    max_per_day: int | None
    is_default: bool
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}


class SmtpTestResponse(BaseModel):
    success: bool
    message: str
