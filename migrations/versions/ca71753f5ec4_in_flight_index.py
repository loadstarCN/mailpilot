"""Build quota and monitoring indexes without blocking writes on email_tasks."""

import sqlalchemy as sa
from alembic import op

revision = "ca71753f5ec4"
down_revision = "d52f6b28a901"
branch_labels = None
depends_on = None

INDEXES = (
    (
        "idx_tasks_in_flight",
        ["smtp_config_id", "delivery_started_at"],
        "status IN ('processing', 'uncertain')",
    ),
    ("idx_tasks_created_at", ["created_at"], None),
    ("idx_tasks_sent_at", ["sent_at"], "sent_at IS NOT NULL"),
    (
        "idx_tasks_recent_delivery",
        [
            "smtp_config_id",
            sa.text("coalesce(sent_at, processing_at, created_at) DESC"),
            sa.text("id DESC"),
        ],
        "status IN ('sent', 'failed', 'partial')",
    ),
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, fields, predicate in INDEXES:
            # 并发建索引中断后可能留下同名无效索引。重跑时只重建该索引。
            if not op.get_context().as_sql:
                invalid = op.get_bind().scalar(
                    sa.text("""
                    SELECT NOT indisvalid FROM pg_index
                     WHERE indexrelid = to_regclass(:name)
                       AND indrelid = 'email_tasks'::regclass
                """),
                    {"name": name},
                )
                if invalid:
                    op.drop_index(name, table_name="email_tasks", postgresql_concurrently=True)
            op.create_index(
                name,
                "email_tasks",
                fields,
                postgresql_where=sa.text(predicate) if predicate else None,
                postgresql_concurrently=True,
                if_not_exists=True,
            )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, _, _ in reversed(INDEXES):
            op.drop_index(
                name, table_name="email_tasks", postgresql_concurrently=True, if_exists=True
            )
