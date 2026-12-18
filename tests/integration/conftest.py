"""需显式指定专用 PostgreSQL 测试库。每个用例使用独立、随机命名的 schema。"""

import os
import re
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.db import session
from app.main import app
from app.models import Base
from app.services import project_service, smtp_service, task_service
from app.worker import loop as worker
from app.worker import smtp_transport
from app.worker.state import worker_state


async def confirmed(client, url, data):
    """先走无脚本确认页，再提交服务端签发的凭证。"""
    first = await client.post(url, data=data)
    assert first.status_code == 200
    ticket = re.search(r'name="_confirmation" value="([^"]+)"', first.text)
    assert ticket, "缺少二次确认"
    return await client.post(url, data=data | {"_confirmation": ticket[1]})


@pytest.fixture
def smtp_mock(monkeypatch):
    mocked = AsyncMock(return_value=({}, "accepted"))

    async def deliver(*args, **kwargs):
        # 保留真实的投递边界，只有网络传输模拟为已接受。
        await kwargs["before_data"]()
        return await mocked(*args, **kwargs)

    monkeypatch.setattr(smtp_transport, "send", deliver)
    return mocked


@pytest_asyncio.fixture(autouse=True)
async def database(monkeypatch, smtp_mock):
    url = os.getenv("MAILPILOT_TEST_DATABASE_URL")
    if not url:
        pytest.skip("未指定 MAILPILOT_TEST_DATABASE_URL，跳过 PostgreSQL 集成测试")
    parsed = make_url(url)
    if parsed.drivername != "postgresql+asyncpg" or not (parsed.database or "").endswith("_test"):
        pytest.fail("必须指定独立的 postgresql+asyncpg 测试库，库名以 _test 结尾")
    schema = "mp_test_" + uuid.uuid4().hex
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session, "async_session_maker", maker)
    monkeypatch.setattr(session, "engine", engine)
    monkeypatch.setattr(settings, "smtp_trusted_endpoints", "smtp.invalid:465")

    monkeypatch.setattr(worker, "post_webhook", AsyncMock(return_value=204))
    monkeypatch.setattr(worker_state, "running", False)
    monkeypatch.setattr(worker_state, "active_count", 0)
    monkeypatch.setattr(worker_state, "last_poll", None)
    monkeypatch.setattr(worker_state, "callbacks", None)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            assert (await conn.execute(text("SELECT current_schema()"))).scalar_one() == schema
            await conn.run_sync(Base.metadata.create_all)
        try:
            yield maker
        finally:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def project(database):
    async with database() as db:
        return await project_service.create_project(db, "integration")


@pytest_asyncio.fixture
async def client(project):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test.example",
        headers={"X-API-Key": project.api_key},
    ) as client:
        yield client


@pytest.fixture
def configure(database, project):
    async def create(**kwargs):
        options = (
            dict(
                name="test",
                host="smtp.invalid",
                port=465,
                use_ssl=True,
                use_tls=False,
                username="test@example.com",
                password="temporary",
                from_email="test@example.com",
                is_default=True,
            )
            | kwargs
        )
        async with database() as db:
            return await smtp_service.create_smtp_config(db, project.id, **options)

    return create


@pytest.fixture
def enqueue(database, project):
    async def create(**kwargs):
        options = dict(to_addrs=["test@example.com"], subject="test", body_text="test") | kwargs
        async with database() as db:
            return await task_service.create_task(db, project.id, **options)

    return create


@pytest.fixture
def claim(database):
    async def fetch():
        async with database() as db:
            return await worker.fetch_next_task(db)

    return fetch
