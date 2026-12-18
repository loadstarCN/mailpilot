"""通过真实 Alembic 入口验证带数据的升级、降级和失败回滚。"""

import asyncio
import os
import secrets
import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext import asyncio as sa_async
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings
from app.core.security import CryptoService, project_digest

BASE = "eb5ab6aa208d"
PREVIOUS = "10e6bc09a45e"
RELEASE = "b7e2d4c5a621"


@pytest.fixture
def migration(monkeypatch):
    url = os.getenv("MAILPILOT_TEST_DATABASE_URL")
    if not url:
        pytest.skip("需要专用 PostgreSQL 测试库")
    target = make_url(url)
    if target.drivername != "postgresql+asyncpg" or not (target.database or "").endswith("_test"):
        pytest.fail("必须指定独立的 postgresql+asyncpg 测试库，库名以 _test 结尾")
    schema = "mp_migration_" + uuid.uuid4().hex
    cfg = Config()
    cfg.set_main_option("script_location", "migrations")
    key = secrets.token_hex(32)

    def connect(location, **kwargs):
        assert location == url
        return create_async_engine(
            location,
            connect_args={"server_settings": {"search_path": schema}},
            hide_parameters=True,
        )

    async def execute(sql, params, *, own_schema=True):
        engine = connect(url) if own_schema else create_async_engine(url, hide_parameters=True)
        try:
            async with engine.begin() as conn:
                if own_schema:
                    assert await conn.scalar(text("SELECT current_schema()")) == schema
                result = await conn.execute(text(sql), params)
                return result.one() if result.returns_rows else None
        finally:
            await engine.dispose()

    def query(sql, **params):
        return asyncio.run(execute(sql, params))

    def migrate(action, revision, secret=key):
        with monkeypatch.context() as changes:
            changes.setattr(settings, "secret_key", secret)
            changes.setattr(settings, "session_secret_key", key)
            changes.setattr(settings, "database_url", url)
            changes.setattr(sa_async, "create_async_engine", connect)
            action(cfg, revision)

    asyncio.run(execute(f'CREATE SCHEMA "{schema}"', {}, own_schema=False))
    try:
        yield migrate, query, key
    finally:
        asyncio.run(execute(f'DROP SCHEMA "{schema}" CASCADE', {}, own_schema=False))


def test_failed_migration_keeps_all_data(migration):
    migrate, query, key = migration
    other = secrets.token_hex(32)
    original = secrets.token_hex(32)
    project, smtp, task = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    migrate(command.upgrade, BASE)
    query(
        "INSERT INTO projects (id,name,api_key,is_active) VALUES (:id,'demo',:k,true)",
        id=project,
        k=original,
    )
    query(
        """INSERT INTO smtp_configs
        (id,project_id,host,port,username,password,use_tls,use_ssl,from_email,max_per_hour,is_default,is_active)
        VALUES (:id,:pid,'smtp.invalid',465,'demo',:c,false,true,'a@example.com',10,true,false)""",
        id=smtp,
        pid=project,
        c=CryptoService(key).encrypt("synthetic"),
    )
    with pytest.raises(ValueError, match="无法解密"):
        migrate(command.upgrade, RELEASE, other)
    assert query("SELECT version_num FROM alembic_version")[0] == BASE
    assert query("SELECT is_default FROM smtp_configs")[0] is True
    assert query("SELECT api_key FROM projects")[0] == original
    migrate(command.upgrade, RELEASE)
    assert query("SELECT is_default FROM smtp_configs")[0] is False
    query(
        """INSERT INTO email_tasks
        (id,project_id,to_addrs,subject,priority,status,retry_count,max_retries,delivery_round)
        VALUES (:id,:pid,ARRAY['one@example.com'],'test',0,'sent',0,3,2)""",
        id=task,
        pid=project,
    )
    query(
        """INSERT INTO submission_keys(project_id,key_hash,request_hash,task_id)
        VALUES (:pid,'key','hash',:id)""",
        pid=project,
        id=task,
    )
    query(
        """INSERT INTO webhook_events(id,task_id,delivery_round,status)
        VALUES (:id,:tid,2,'sent')""",
        id=uuid.uuid4(),
        tid=task,
    )

    def preserved():
        assert tuple(
            query("""SELECT version_num, (SELECT count(*) FROM submission_keys),
            (SELECT count(*) FROM webhook_events), (SELECT delivery_round FROM email_tasks),
            (SELECT revision FROM smtp_configs) FROM alembic_version""")
        ) == (RELEASE, 1, 1, 2, 1)

    with pytest.raises(DBAPIError, match="Drain pending webhook events"):
        migrate(command.downgrade, BASE)
    preserved()
    query("UPDATE webhook_events SET finished_at=now(),next_attempt_at=NULL")
    with pytest.raises(ValueError, match="无法解密"):
        migrate(command.downgrade, BASE, other)
    preserved()
    query("UPDATE projects SET api_key_hash='corrupt'")
    with pytest.raises(ValueError, match="摘要不匹配"):
        migrate(command.downgrade, BASE)
    preserved()
    query("UPDATE projects SET api_key_hash=:h", h=project_digest(original))
    migrate(command.downgrade, BASE)
    assert query("SELECT api_key FROM projects")[0] == original
    migrate(command.upgrade, RELEASE)
    assert query("SELECT api_key_hash FROM projects")[0] == project_digest(original)


def test_bound_route_survives_upgrade_and_downgrade(migration):
    migrate, query, key = migration
    project, smtp, task = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    migrate(command.upgrade, BASE)
    query(
        "INSERT INTO projects (id,name,api_key,is_active) VALUES (:id,'demo',:k,true)",
        id=project,
        k=secrets.token_hex(32),
    )
    query(
        """INSERT INTO smtp_configs
        (id,project_id,host,port,username,password,use_tls,use_ssl,from_email,max_per_hour,is_default,is_active)
        VALUES (:id,:pid,'smtp.invalid',465,'demo',:c,false,true,'a@example.com',10,true,true)""",
        id=smtp,
        pid=project,
        c=CryptoService(key).encrypt("synthetic"),
    )
    migrate(command.upgrade, PREVIOUS)
    query(
        """INSERT INTO email_tasks
        (id,project_id,smtp_config_id,to_addrs,subject,priority,status,retry_count,max_retries)
        VALUES (:id,:pid,:sid,ARRAY['one@example.com'],'test',0,'retry',1,3)""",
        id=task,
        pid=project,
        sid=smtp,
    )
    migrate(command.upgrade, RELEASE)
    query("DELETE FROM smtp_configs WHERE id=:id", id=smtp)
    assert tuple(query("SELECT smtp_config_id,bound_smtp_id FROM email_tasks")) == (None, smtp)
    migrate(command.downgrade, PREVIOUS)
    assert query("SELECT requested_smtp_id FROM email_tasks")[0] == smtp
