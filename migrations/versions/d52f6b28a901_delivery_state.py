"""Track SMTP reservations, ownership, failed recipients and requested routes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "d52f6b28a901"
down_revision = "61993cb24a06"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("email_tasks", sa.Column("requested_smtp_id", sa.Uuid()))
    op.add_column("email_tasks", sa.Column("claim_id", sa.Uuid()))
    op.add_column("email_tasks", sa.Column("retry_task_id", sa.Uuid()))
    op.add_column("email_tasks", sa.Column("delivery_started_at", sa.DateTime(timezone=True)))
    op.add_column("email_tasks", sa.Column("rejected_recipients", JSONB()))
    # 旧版未区分默认通道与显式通道。保留已绑定的通道，避免重试时换身份。
    op.execute("""
        UPDATE email_tasks SET requested_smtp_id = smtp_config_id
         WHERE smtp_config_id IS NOT NULL AND status IN ('pending','retry','processing','failed')
    """)
    # 旧进程没有写入提交边界，升级时不能假定这些邮件未发送。
    op.execute("""
        UPDATE email_tasks
           SET status = 'uncertain', error = '升级前正在处理，请核对 SMTP 记录',
               delivery_started_at = coalesce(processing_at, now())
         WHERE status = 'processing'
    """)
    # 同时存在多个默认配置时，优先保留已启用、创建时间最近的一项。
    op.execute("""
        WITH ranked AS (
            SELECT id, row_number() OVER (
                PARTITION BY project_id ORDER BY is_active DESC, created_at DESC, id
            ) AS n
            FROM smtp_configs WHERE is_default
        )
        UPDATE smtp_configs SET is_default = false
        WHERE id IN (SELECT id FROM ranked WHERE n > 1)
    """)
    op.create_index(
        "uq_smtp_default_per_project",
        "smtp_configs",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("is_default"),
    )


def downgrade() -> None:
    op.drop_index("uq_smtp_default_per_project", table_name="smtp_configs")
    for name in (
        "rejected_recipients",
        "delivery_started_at",
        "retry_task_id",
        "claim_id",
        "requested_smtp_id",
    ):
        op.drop_column("email_tasks", name)
