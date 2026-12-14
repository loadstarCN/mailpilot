from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://user:password@localhost:5432/mailpilot"
    secret_key: str = ""

    host: str = "0.0.0.0"
    port: int = 8000

    worker_concurrency: int = Field(5, ge=1, le=100)
    worker_poll_interval: float = Field(1.0, gt=0, le=60)
    smtp_timeout: float = Field(45, gt=0, le=180)
    # 仅服务器运维人员可批准内网、非标准端口或明文 SMTP。
    smtp_trusted_endpoints: str = ""

    admin_default_username: str = Field("admin", min_length=1, max_length=50)
    admin_default_password: str = ""

    session_secret_key: str | None = None
    session_max_age: int = Field(86400, ge=1)

    @field_validator("admin_default_username")
    @classmethod
    def validate_admin_username(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("初始化管理员用户名无效")
        return value.strip()

    @property
    def effective_session_secret(self) -> str:
        return self.session_secret_key or self.secret_key

    def validate_startup(self) -> None:
        for name, key in (
            ("SECRET_KEY", self.secret_key),
            ("SESSION_SECRET_KEY", self.effective_session_secret),
        ):
            if len(key.strip().encode()) < 32:
                raise RuntimeError(f"{name} 必须是至少 32 字节的随机密钥")

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


settings = Settings()
