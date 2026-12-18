import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import aiosmtplib
from sqlalchemy import and_, case, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from ..config import settings
from ..core.outbound import InvalidDestination, smtp_connection_options, validate_smtp_endpoint
from ..core.security import CryptoService
from ..models.email_task import EmailTask
from ..models.project import Project
from ..models.smtp_config import SmtpConfig

# 限流窗口：window → (SQL 时间间隔, 窗口时长, 提示文案)
_RATE_WINDOWS = {
    "hour": ("interval '1 hour'", timedelta(hours=1), "每小时"),
    "day": ("interval '24 hours'", timedelta(hours=24), "每天"),
}


class StaleConfig(Exception):
    """编辑表单的版本已经过期。"""


class RateLimitExceeded(Exception):
    """SMTP 发送频率超限，携带限流窗口结束时间

    window 区分触发的是每小时（"hour"）还是每天（"day"）上限，limit 为该窗口的上限
    """

    def __init__(self, limit: int, retry_after: datetime, window: str = "hour"):
        self.limit = limit
        self.retry_after = retry_after
        self.window = window
        super().__init__(f"超过{_RATE_WINDOWS[window][2]} {limit} 封限制")


def usage_in_window(cutoff):
    """额度检查与通道仪表盘共用一个口径，包含已接受、已预留及待核实邮件。"""
    delivered = and_(
        or_(EmailTask.status == "sent", EmailTask.status == "partial"),
        EmailTask.sent_at >= cutoff,
    )
    reserved = and_(
        EmailTask.status.in_(["processing", "uncertain"]),
        or_(EmailTask.reserved_at.is_not(None), EmailTask.delivery_started_at.is_not(None)),
        or_(EmailTask.status == "processing", EmailTask.delivery_started_at >= cutoff),
    )
    return or_(delivered, reserved)


async def _count_sent_in_window(
    db: AsyncSession, smtp_config_id, interval: str
) -> tuple[int, datetime | None]:
    cutoff = func.now() - text(interval)
    # 占用最后一个名额的发送可能失败。在途时短暂延后再检查，避免空等一天。
    effective_time = case(
        (EmailTask.status == "processing", cutoff + text("interval '10 seconds'")),
        else_=func.coalesce(EmailTask.sent_at, EmailTask.delivery_started_at),
    )
    result = await db.execute(
        select(func.count(EmailTask.id), func.min(effective_time)).where(
            EmailTask.smtp_config_id == smtp_config_id, usage_in_window(cutoff)
        )
    )
    count, earliest = result.one()
    return count, earliest


async def check_rate_limit(db: AsyncSession, smtp_config_id) -> None:
    """检查近 1 小时 / 近 24 小时发送量是否超出限制，超限时抛出 RateLimitExceeded

    每天上限按滚动 24 小时计：任意 24 小时内不超，任何自然日也就不会超。
    两个窗口同时超限时，按结束更晚的窗口抛出（retry_after 取较晚者）。
    """
    config = await db.get(SmtpConfig, smtp_config_id)
    if not config:
        return
    limits = [("hour", config.max_per_hour)]
    if config.max_per_day:  # None / 0 表示不限
        limits.append(("day", config.max_per_day))

    exceeded: RateLimitExceeded | None = None
    for window, limit in limits:
        interval, duration, _ = _RATE_WINDOWS[window]
        count, earliest_sent_at = await _count_sent_in_window(db, smtp_config_id, interval)
        if not count or count < limit:
            continue
        # 窗口内最早一封移出窗口后才有空位
        retry_after = earliest_sent_at + duration + timedelta(seconds=5)
        # 确保 retry_after 带时区信息
        if retry_after.tzinfo is None:
            retry_after = retry_after.replace(tzinfo=timezone.utc)
        if exceeded is None or retry_after > exceeded.retry_after:
            exceeded = RateLimitExceeded(limit, retry_after, window)
    if exceeded:
        raise exceeded


_crypto = CryptoService(settings.secret_key)


async def _clear_project_defaults(
    db: AsyncSession,
    project_id: uuid.UUID,
    exclude_id: uuid.UUID | None = None,
) -> None:
    """将同项目其他配置的 is_default 清为 False（排他性保证）"""
    stmt = update(SmtpConfig).where(
        SmtpConfig.project_id == project_id,
        SmtpConfig.is_default.is_(True),
    )
    if exclude_id is not None:
        stmt = stmt.where(SmtpConfig.id != exclude_id)
    await db.execute(stmt.values(is_default=False, revision=SmtpConfig.revision + 1))


def _validate_default(is_default: bool, is_active: bool) -> None:
    if is_default and not is_active:
        raise InvalidDestination("停用的通道不能设为默认，请先选择其他默认通道或取消默认")


async def create_smtp_config(
    db: AsyncSession,
    project_id: uuid.UUID,
    *,
    name: str | None,
    host: str,
    port: int,
    username: str,
    password: str,
    use_tls: bool = True,
    use_ssl: bool = False,
    from_email: str,
    from_name: str | None = None,
    max_per_hour: int = 100,
    max_per_day: int | None = None,
    is_default: bool = False,
    is_active: bool = True,
) -> SmtpConfig:
    validate_smtp_endpoint(host, port, use_tls or use_ssl)
    _validate_default(is_default, is_active)
    if is_default:
        await db.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
        await _clear_project_defaults(db, project_id)
    config = SmtpConfig(
        project_id=project_id,
        name=name,
        host=host,
        port=port,
        username=username,
        password=_crypto.encrypt(password),
        use_tls=use_tls and not use_ssl,
        use_ssl=use_ssl,
        from_email=from_email,
        from_name=from_name,
        max_per_hour=max_per_hour,
        max_per_day=max_per_day,
        is_default=is_default,
        is_active=is_active,
    )
    db.add(config)
    await db.commit()
    await db.refresh(config)
    return config


async def list_smtp_configs(
    db: AsyncSession, project_id: uuid.UUID | None = None
) -> list[SmtpConfig]:
    stmt = (
        select(SmtpConfig)
        .options(defer(SmtpConfig.password))
        .order_by(SmtpConfig.created_at.desc())
    )
    if project_id:
        stmt = stmt.where(SmtpConfig.project_id == project_id)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_smtp_config(db: AsyncSession, config_id: uuid.UUID) -> SmtpConfig | None:
    return await db.get(SmtpConfig, config_id)


async def get_default_config(db: AsyncSession, project_id: uuid.UUID) -> SmtpConfig | None:
    result = await db.execute(
        select(SmtpConfig).where(
            SmtpConfig.project_id == project_id,
            SmtpConfig.is_default.is_(True),
            SmtpConfig.is_active.is_(True),
        )
    )
    return result.scalar_one_or_none()


async def update_smtp_config(
    db: AsyncSession,
    config_id: uuid.UUID,
    *,
    expected_revision: str | None = None,
    **kwargs,
) -> SmtpConfig | None:
    if kwargs.get("is_default"):
        # 先串行化同一项目下的默认通道切换，再锁通道，避免并发切换锁顺序相反。
        project_id = (
            select(SmtpConfig.project_id).where(SmtpConfig.id == config_id).scalar_subquery()
        )
        await db.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    config = await db.get(SmtpConfig, config_id, with_for_update=True, populate_existing=True)
    if not config:
        return None

    if expected_revision is not None and expected_revision != str(config.revision):
        raise StaleConfig

    def effective(key):
        return kwargs[key] if kwargs.get(key) is not None else getattr(config, key)

    _validate_default(effective("is_default"), effective("is_active"))
    password = kwargs.pop("password", None)
    if password == "":
        raise InvalidDestination("SMTP 密码不能为空")
    if kwargs.get("use_ssl"):
        kwargs["use_tls"] = False
    elif kwargs.get("use_tls"):
        kwargs["use_ssl"] = False
    target_changed = any(
        kwargs.get(key) is not None and kwargs[key] != getattr(config, key)
        for key in ("host", "port", "username", "use_tls", "use_ssl")
    )
    if target_changed and not password:
        raise InvalidDestination("修改连接目标、用户名或传输模式时必须重新输入 SMTP 密码")
    if target_changed or password or kwargs.get("is_active"):
        validate_smtp_endpoint(
            effective("host"), effective("port"), effective("use_ssl") or effective("use_tls")
        )
    if password:
        config.password = _crypto.encrypt(password)
    config.revision = SmtpConfig.revision + 1
    if kwargs.get("is_default"):
        await _clear_project_defaults(db, config.project_id, exclude_id=config_id)
    for key, value in kwargs.items():
        if value is not None or key == "max_per_day":
            if key in {"name", "from_name"} and value == "":
                value = None
            setattr(config, key, value)
    await db.commit()
    await db.refresh(config)
    return config


async def delete_smtp_config(db: AsyncSession, config_id: uuid.UUID) -> bool:
    # 预留额度和删除持有同一个通道锁，网络投递期间只依靠在途记录。
    config = await db.get(SmtpConfig, config_id, with_for_update=True)
    if not config:
        return False
    active = await db.scalar(
        select(EmailTask.id)
        .where(EmailTask.smtp_config_id == config_id, EmailTask.status == "processing")
        .limit(1)
    )
    if active:
        return False
    await db.delete(config)
    await db.commit()
    return True


async def test_connection(db: AsyncSession, config_id: uuid.UUID) -> tuple[bool, str]:
    config = await db.get(SmtpConfig, config_id)
    if not config:
        return False, "配置不存在"
    # 外部握手不占用数据库连接，错误中也不回显凭据或服务器原文。
    db.expunge(config)
    await db.rollback()
    try:
        password = _crypto.decrypt(config.password)
        async with asyncio.timeout(settings.smtp_timeout):
            options = await smtp_connection_options(config)
            try:
                smtp = aiosmtplib.SMTP(**options)
            except ValueError:
                if "sock" in options:
                    options["sock"].close()
                raise
            try:
                await smtp.connect()
                await smtp.login(config.username, password)
                await smtp.quit()
            finally:
                smtp.close()
        return True, "连接成功"
    except InvalidDestination as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"SMTP 连接失败（{type(exc).__name__}）"


def decrypt_password(encrypted: str) -> str:
    return _crypto.decrypt(encrypted)
