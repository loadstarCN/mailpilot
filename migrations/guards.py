"""在同一迁移事务内检查密钥，不允许手工执行 Alembic 绕过发布预检。"""

from alembic import context, op

from app.config import settings
from app.maintenance import check_credentials, check_project_keys


def verify_keys(*, draining=False):
    if context.is_offline_mode():
        raise RuntimeError("密钥校验需要在线连接数据库")
    settings.validate_startup()
    op.execute("LOCK TABLE projects, smtp_configs IN SHARE ROW EXCLUSIVE MODE")
    op.run_async(check_credentials, settings.secret_key)
    op.run_async(check_project_keys, settings.secret_key)
    if draining:
        op.execute("LOCK TABLE webhook_events IN SHARE ROW EXCLUSIVE MODE")
        op.execute("""
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM webhook_events WHERE finished_at IS NULL) THEN
                    RAISE EXCEPTION 'Drain pending webhook events before downgrade';
                END IF;
            END $$;
        """)
