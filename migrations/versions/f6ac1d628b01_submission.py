"""Separate quota reservation and SMTP submission. Require active default routes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f6ac1d628b01"
down_revision = "eb5ab6aa208d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 不自动选择替代发件身份。原来已停用的默认项本来就不能用于发送。
    op.execute("UPDATE smtp_configs SET is_default = false WHERE is_default AND NOT is_active")
    op.create_check_constraint(
        "ck_smtp_default_active", "smtp_configs", "NOT is_default OR is_active"
    )
    for column in (
        sa.Column("reserved_at", sa.DateTime(timezone=True)),
        sa.Column("result_at", sa.DateTime(timezone=True)),
        sa.Column("smtp_message_id", sa.Text()),
        sa.Column("smtp_from", sa.String(255)),
        sa.Column("smtp_name", sa.String(255)),
        sa.Column("attempt_history", JSONB()),
    ):
        op.add_column("email_tasks", column)


def downgrade() -> None:
    # 回到旧 Worker 前，不能把已有额度预留的任务误认为未开始投递。
    op.execute("""
        UPDATE email_tasks SET delivery_started_at = reserved_at
        WHERE status = 'processing' AND delivery_started_at IS NULL AND reserved_at IS NOT NULL
    """)
    for name in (
        "attempt_history",
        "smtp_name",
        "smtp_from",
        "smtp_message_id",
        "result_at",
        "reserved_at",
    ):
        op.drop_column("email_tasks", name)
    op.drop_constraint("ck_smtp_default_active", "smtp_configs", type_="check")
