"""Allow a revocable, limited per-project sender credential."""

import sqlalchemy as sa
from alembic import op

revision = "eb5ab6aa208d"
down_revision = "ca71753f5ec4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("sender_key_hash", sa.String(64)))
    op.create_index("ix_projects_sender_key_hash", "projects", ["sender_key_hash"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_projects_sender_key_hash", table_name="projects")
    op.drop_column("projects", "sender_key_hash")
