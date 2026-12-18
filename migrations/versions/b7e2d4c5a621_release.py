"""Preserve delivery routing and requeue time, guard concurrent SMTP edits."""

import sqlalchemy as sa
from alembic import op

from migrations.guards import verify_keys

revision = "b7e2d4c5a621"
down_revision = "10e6bc09a45e"
branch_labels = None
depends_on = None


def upgrade():
    verify_keys()
    op.add_column(
        "smtp_configs", sa.Column("revision", sa.Integer(), nullable=False, server_default="1")
    )
    op.add_column("email_tasks", sa.Column("bound_smtp_id", sa.Uuid()))
    op.add_column("email_tasks", sa.Column("queued_at", sa.DateTime(timezone=True)))
    # 已绑定的活跃任务不因升级切换发件身份。已完成的历史记录无需整表重写。
    op.execute("""
        UPDATE email_tasks SET bound_smtp_id = smtp_config_id
        WHERE smtp_config_id IS NOT NULL AND status IN ('retry','processing','pending')
    """)
    op.create_index(
        "idx_tasks_due",
        "email_tasks",
        [sa.text("greatest(coalesce(queued_at, created_at), scheduled_at, next_retry_at)")],
        postgresql_where=sa.text("status IN ('pending','retry')"),
    )


def downgrade():
    verify_keys(draining=True)
    # 旧版本用 requested_smtp_id 防止已删除的通道回落到默认值。
    op.execute("""
        UPDATE email_tasks SET requested_smtp_id = bound_smtp_id
        WHERE bound_smtp_id IS NOT NULL AND requested_smtp_id IS NULL
          AND status IN ('pending','retry','processing','failed')
    """)
    op.drop_index("idx_tasks_addresses_trgm", table_name="email_tasks", if_exists=True)
    op.drop_index("idx_tasks_subject_trgm", table_name="email_tasks", if_exists=True)
    op.execute("DROP FUNCTION IF EXISTS mp_addresses_v1(varchar[], varchar[], varchar[])")
    op.drop_index("idx_tasks_due", table_name="email_tasks")
    op.drop_column("email_tasks", "queued_at")
    op.drop_column("email_tasks", "bound_smtp_id")
    op.drop_column("smtp_configs", "revision")
