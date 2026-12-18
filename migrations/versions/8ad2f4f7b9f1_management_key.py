"""Keep existing client keys usable, authenticate by digest, encrypt recoverable values."""

import sqlalchemy as sa
from alembic import context, op

from app.config import settings
from app.core.security import project_crypto, project_digest
from migrations.guards import verify_keys

revision = "8ad2f4f7b9f1"
down_revision = "f6ac1d628b01"
branch_labels = None
depends_on = None


def _connection():
    if context.is_offline_mode():
        raise RuntimeError("管理密钥迁移需要连接数据库，不支持离线 SQL")
    settings.validate_startup()
    return op.get_bind(), project_crypto(settings.secret_key)


def upgrade() -> None:
    verify_keys()
    conn, crypto = _connection()
    op.add_column("projects", sa.Column("api_key_hash", sa.String(64)))
    op.add_column("projects", sa.Column("api_key_encrypted", sa.String(500)))
    for project_id, key in conn.execute(sa.text("SELECT id, api_key FROM projects")):
        encrypted = crypto.encrypt(key)
        if crypto.decrypt(encrypted) != key:
            raise RuntimeError("管理密钥迁移校验失败")
        conn.execute(
            sa.text(
                "UPDATE projects SET api_key_encrypted=:encrypted, api_key_hash=:digest WHERE id=:id"
            ),
            {"encrypted": encrypted, "digest": project_digest(key), "id": project_id},
        )
    op.alter_column("projects", "api_key_hash", nullable=False)
    op.alter_column("projects", "api_key_encrypted", nullable=False)
    op.create_index("ix_projects_api_key_hash", "projects", ["api_key_hash"], unique=True)
    op.drop_index("ix_projects_api_key", table_name="projects")
    op.drop_column("projects", "api_key")


def downgrade() -> None:
    verify_keys()
    conn, crypto = _connection()
    op.add_column("projects", sa.Column("api_key", sa.String(64)))
    for project_id, encrypted, digest in conn.execute(
        sa.text("SELECT id, api_key_encrypted, api_key_hash FROM projects")
    ):
        key = crypto.decrypt(encrypted)
        if project_digest(key) != digest:
            raise RuntimeError("管理密钥还原校验失败")
        conn.execute(
            sa.text("UPDATE projects SET api_key=:key WHERE id=:id"), {"key": key, "id": project_id}
        )
    op.alter_column("projects", "api_key", nullable=False)
    op.create_index("ix_projects_api_key", "projects", ["api_key"], unique=True)
    op.drop_index("ix_projects_api_key_hash", table_name="projects")
    op.drop_column("projects", "api_key_hash")
    op.drop_column("projects", "api_key_encrypted")
