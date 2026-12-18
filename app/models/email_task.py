import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, generate_uuid


class EmailTask(Base):
    __tablename__ = "email_tasks"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=generate_uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    smtp_config_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("smtp_configs.id", ondelete="SET NULL")
    )
    # 保留调用方指定的通道，即使外键因删除变为 NULL 也不能回退到默认配置。
    requested_smtp_id: Mapped[uuid.UUID | None]
    # 同轮首次预留的实际通道，独立于可能被置空的外键。
    bound_smtp_id: Mapped[uuid.UUID | None]
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_id: Mapped[uuid.UUID | None]
    retry_task_id: Mapped[uuid.UUID | None]
    reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    smtp_message_id: Mapped[str | None] = mapped_column(Text)
    smtp_from: Mapped[str | None] = mapped_column(String(255))
    smtp_name: Mapped[str | None] = mapped_column(String(255))
    attempt_history: Mapped[list | None] = mapped_column(JSONB)
    rejected_recipients: Mapped[dict | None] = mapped_column(JSONB)
    to_addrs: Mapped[list[str]] = mapped_column(ARRAY(String))
    cc_addrs: Mapped[list[str] | None] = mapped_column(ARRAY(String))
    bcc_addrs: Mapped[list[str] | None] = mapped_column(ARRAY(String))
    reply_to: Mapped[str | None] = mapped_column(String(255))
    subject: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str | None] = mapped_column(Text)
    body_text: Mapped[str | None] = mapped_column(Text)
    template_id: Mapped[str | None] = mapped_column(String(100))
    template_vars: Mapped[dict | None] = mapped_column(JSONB)
    attachments: Mapped[list | None] = mapped_column(JSONB)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    delivery_round: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    max_retries: Mapped[int] = mapped_column(Integer, default=3)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)
    webhook_url: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processing_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    project = relationship("Project", back_populates="email_tasks")
    smtp_config = relationship("SmtpConfig")

    @classmethod
    def outcome_time(cls):
        return func.coalesce(
            cls.result_at, cls.sent_at, cls.delivery_started_at, cls.processing_at, cls.created_at
        )

    @classmethod
    def due_at(cls):
        return func.greatest(
            func.coalesce(cls.queued_at, cls.created_at), cls.scheduled_at, cls.next_retry_at
        )

    @property
    def temporary_refusals(self) -> set[str]:
        return {
            address
            for address, reply in (self.rejected_recipients or {}).items()
            if 400 <= reply["code"] < 500
        }

    __table_args__ = (
        Index("idx_tasks_created_at", "created_at"),
        Index("idx_tasks_sent_at", "sent_at", postgresql_where=sent_at.is_not(None)),
        Index(
            "idx_tasks_recent_delivery",
            "smtp_config_id",
            func.coalesce(sent_at, processing_at, created_at).desc(),
            id.desc(),
            postgresql_where=status.in_(["sent", "failed", "partial"]),
        ),
        Index(
            "idx_tasks_pending",
            priority.desc(),
            created_at.asc(),
            postgresql_where=(status.in_(["pending", "retry"])),
        ),
        Index(
            "idx_tasks_due",
            func.greatest(func.coalesce(queued_at, created_at), scheduled_at, next_retry_at),
            postgresql_where=status.in_(["pending", "retry"]),
        ),
        Index(
            "idx_tasks_project_status",
            "project_id",
            "status",
            created_at.desc(),
        ),
        Index(
            "idx_tasks_in_flight",
            "smtp_config_id",
            "delivery_started_at",
            postgresql_where=status.in_(["processing", "uncertain"]),
        ),
        # 限流统计：按 SMTP 配置统计近 1 小时 / 24 小时已发送数量
        Index(
            "idx_tasks_smtp_status_sent",
            "smtp_config_id",
            "status",
            "sent_at",
        ),
    )
