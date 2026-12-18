"""请求去重记录与持久化回调。生命周期均受原始邮件任务约束。"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, generate_uuid


class SubmissionKey(Base):
    __tablename__ = "submission_keys"

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    # 抢占键后才解析模板并创建任务，在同一事务提交时检查外键。
    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("email_tasks.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
        unique=True,
    )


class WebhookEvent(Base):
    __tablename__ = "webhook_events"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=generate_uuid)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("email_tasks.id", ondelete="CASCADE"))
    delivery_round: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    lease_id: Mapped[uuid.UUID | None]
    last_error: Mapped[str | None] = mapped_column(String(120))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("task_id", "delivery_round", name="uq_event_task_round"),
        Index("idx_webhook_due", "next_attempt_at", "id", postgresql_where=finished_at.is_(None)),
        Index("idx_webhook_errors", "finished_at", postgresql_where=last_error.is_not(None)),
    )
