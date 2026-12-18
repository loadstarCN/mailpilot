from collections.abc import AsyncGenerator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

engine = None
display_zone = ZoneInfo("UTC")
async_session_maker: async_sessionmaker[AsyncSession] | None = None


async def database_timezone(conn: AsyncConnection) -> ZoneInfo:
    """发布预检和启动共用同一时区校验，避免统计周期与管理端日期不一致。"""
    zone = await conn.scalar(text("SHOW TIME ZONE"))
    try:
        return ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        # PostgreSQL 固定偏移可显示为 <+08>-08，Windows 读取该名称时会抛出 OSError。
        raise RuntimeError(
            "请将 PostgreSQL TimeZone 设为 IANA 时区名，如 Asia/Shanghai 或 UTC"
        ) from exc


async def init_db(database_url: str) -> None:
    global engine, async_session_maker, display_zone
    engine = create_async_engine(database_url, pool_size=10, max_overflow=20, hide_parameters=True)
    try:
        async with engine.connect() as conn:
            display_zone = await database_timezone(conn)
    except BaseException:
        await close_db()
        raise
    async_session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def close_db() -> None:
    global engine, async_session_maker
    if engine:
        await engine.dispose()
        engine = None
        async_session_maker = None


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    assert async_session_maker is not None, "Database not initialized"
    async with async_session_maker() as session:
        yield session
