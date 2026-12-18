"""Project-scoped submission keys and transactional webhook events."""

import sqlalchemy as sa
from alembic import op

from migrations.guards import verify_keys

revision = "10e6bc09a45e"
down_revision = "8ad2f4f7b9f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "email_tasks", sa.Column("delivery_round", sa.Integer(), server_default="1", nullable=False)
    )
    op.create_table(
        "submission_keys",
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("key_hash", sa.String(64), primary_key=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column(
            "task_id",
            sa.Uuid(),
            sa.ForeignKey(
                "email_tasks.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"
            ),
            nullable=False,
            unique=True,
        ),
    )
    op.create_table(
        "webhook_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "task_id",
            sa.Uuid(),
            sa.ForeignKey("email_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("delivery_round", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("lease_id", sa.Uuid()),
        sa.Column("last_error", sa.String(120)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("task_id", "delivery_round", name="uq_event_task_round"),
    )
    op.create_index(
        "idx_webhook_due",
        "webhook_events",
        ["next_attempt_at", "id"],
        postgresql_where=sa.text("finished_at IS NULL"),
    )
    op.create_index(
        "idx_webhook_errors",
        "webhook_events",
        ["finished_at"],
        postgresql_where=sa.text("last_error IS NOT NULL"),
    )


def downgrade() -> None:
    verify_keys(draining=True)
    op.drop_table("webhook_events")
    op.drop_table("submission_keys")
    op.drop_column("email_tasks", "delivery_round")
