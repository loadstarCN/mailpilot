import uuid

from sqlalchemy import Boolean, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..config import settings
from ..core.security import project_crypto, project_digest
from .base import Base, TimestampMixin, generate_uuid


class Project(TimestampMixin, Base):
    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=generate_uuid)
    name: Mapped[str] = mapped_column(String(100))
    api_key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    api_key_encrypted: Mapped[str] = mapped_column(String(500))
    sender_key_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    smtp_configs = relationship(
        "SmtpConfig", back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )
    email_tasks = relationship(
        "EmailTask", back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )
    email_templates = relationship(
        "EmailTemplate",
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    @property
    def api_key(self) -> str:
        """只在管理员明确请求单个密钥时解密。API 鉴权使用摘要。"""
        return project_crypto(settings.secret_key).decrypt(self.api_key_encrypted)

    @api_key.setter
    def api_key(self, key: str) -> None:
        self.api_key_hash = project_digest(key)
        self.api_key_encrypted = project_crypto(settings.secret_key).encrypt(key)
