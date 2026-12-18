import asyncio
import time
import uuid
from datetime import datetime, timezone
from weakref import WeakKeyDictionary

from sqlalchemy import func, or_, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.delivery import WebhookEvent
from ..models.email_task import EmailTask
from ..models.project import Project
from ..models.smtp_config import SmtpConfig
from .smtp_service import usage_in_window


async def get_overview(db: AsyncSession, project_id: uuid.UUID | None = None) -> dict:
    """保留按创建时间分组的任务状态，另按实际投递时间计算成功量。"""
    # 在本事务中只计算一次三个日历边界，避免对每条任务反复执行 date_trunc。
    starts = (
        (
            await db.execute(
                select(
                    *(func.date_trunc(unit, func.now()).label(key) for key, unit in PERIODS.items())
                )
            )
        )
        .mappings()
        .one()
    )
    columns = []
    delivered = []
    for period, start in starts.items():
        created = EmailTask.created_at >= start
        columns.append(func.count().filter(created).label(f"{period}_total"))
        for field, status in (
            ("success", "sent"),
            ("failed", "failed"),
            ("partial", "partial"),
            ("uncertain", "uncertain"),
        ):
            columns.append(
                func.count().filter(created, EmailTask.status == status).label(f"{period}_{field}")
            )
        delivered.append(
            func.count().filter(EmailTask.sent_at >= start).label(f"{period}_sent_in_period")
        )
    earliest = min(starts["week"], starts["month"])
    # 拆开不同时间轴的谓词，各自利用 created_at 和 sent_at 上的范围索引。
    by_creation = select(*columns).select_from(EmailTask).where(EmailTask.created_at >= earliest)
    by_delivery = (
        select(*delivered)
        .select_from(EmailTask)
        .where(EmailTask.sent_at >= earliest, EmailTask.status == "sent")
    )
    if project_id:
        by_creation = by_creation.where(EmailTask.project_id == project_id)
        by_delivery = by_delivery.where(EmailTask.project_id == project_id)
    created_rows, sent_rows = by_creation.subquery(), by_delivery.subquery()
    stmt = select(created_rows, sent_rows).join_from(created_rows, sent_rows, true())
    row = (await db.execute(stmt)).mappings().one()
    return {
        period: {
            field: row[f"{period}_{field}"]
            for field in ("total", "success", "failed", "partial", "uncertain", "sent_in_period")
        }
        for period in starts
    }


async def get_trend(
    db: AsyncSession, period: str = "day", project_id: uuid.UUID | None = None
) -> list[dict]:
    # 根据周期确定时间截断粒度和 generate_series 参数
    if period == "day":
        trunc_unit = "hour"
        series_start = "date_trunc('hour', now()) - interval '23 hours'"
        series_end = "date_trunc('hour', now())"
        series_step = "interval '1 hour'"
    elif period == "week":
        trunc_unit = "day"
        series_start = "date_trunc('day', now()) - interval '6 days'"
        series_end = "date_trunc('day', now())"
        series_step = "interval '1 day'"
    else:
        trunc_unit = "day"
        series_start = "date_trunc('day', now()) - interval '29 days'"
        series_end = "date_trunc('day', now())"
        series_step = "interval '1 day'"

    project_filter = "AND t.project_id = :project_id" if project_id else ""

    sql = text(f"""
        SELECT
            gs.bucket AS time_bucket,
            COUNT(t.id) AS total,
            COUNT(t.id) FILTER (WHERE t.status = 'sent') AS success,
            COUNT(t.id) FILTER (WHERE t.status = 'failed') AS failed,
            COUNT(t.id) FILTER (WHERE t.status IN ('failed','partial','uncertain')) AS exceptions
        FROM generate_series(
            {series_start}, {series_end}, {series_step}
        ) AS gs(bucket)
        LEFT JOIN email_tasks t
            ON t.created_at >= {series_start}
            AND t.created_at < {series_end} + {series_step}
            AND date_trunc('{trunc_unit}', t.created_at) = gs.bucket
            {project_filter}
        GROUP BY gs.bucket
        ORDER BY gs.bucket
    """)

    params = {"project_id": project_id} if project_id else {}
    result = await db.execute(sql, params)
    return [
        {
            "time_bucket": row.time_bucket.isoformat(),
            "total": row.total,
            "success": row.success,
            "failed": row.failed,
            "exceptions": row.exceptions,
        }
        for row in result.all()
    ]


PERIODS = {"today": "day", "week": "week", "month": "month"}


async def get_project_ranking(db: AsyncSession, limit: int = 10, *, period="today") -> list[dict]:
    """以实际接受时间统计，部分拒收代表至少一个地址已接收。"""
    stmt = (
        select(
            Project.name,
            func.count(EmailTask.id).label("total"),
            func.count().filter(EmailTask.status == "sent").label("success"),
        )
        .join(EmailTask, EmailTask.project_id == Project.id)
        .where(
            EmailTask.sent_at >= func.date_trunc(PERIODS[period], func.now()),
            EmailTask.status.in_(["sent", "partial"]),
        )
        .group_by(Project.id, Project.name)
        .order_by(func.count(EmailTask.id).desc(), Project.name, Project.id)
        .limit(limit)
    )
    return [dict(row) for row in (await db.execute(stmt)).mappings()]


async def get_recent_failures(db: AsyncSession, limit: int = 20) -> list[dict]:
    stmt = (
        select(
            EmailTask.id,
            EmailTask.subject,
            EmailTask.status,
            EmailTask.outcome_time().label("occurred_at"),
            Project.name.label("project"),
            func.left(EmailTask.error, 150).label("error"),
        )
        .join(Project, EmailTask.project_id == Project.id)
        .where(EmailTask.status.in_(["failed", "partial", "uncertain"]))
        .order_by(EmailTask.outcome_time().desc(), EmailTask.id.desc())
        .limit(limit)
    )
    return [dict(row) for row in (await db.execute(stmt)).mappings()]


async def get_queue_depth(db: AsyncSession) -> dict[str, int]:
    # 只读取活跃队列。预定时间和下次重试时间未到的任务不计为延迟。
    task = EmailTask
    waiting = task.status.in_(["pending", "retry"])
    due = task.due_at()
    stmt = select(
        *(
            func.count().filter(task.status == key).label(key)
            for key in ("pending", "processing", "retry")
        ),
        func.count()
        .filter(waiting, due <= func.now() - text("interval '5 minutes'"))
        .label("delayed"),
        func.count().filter(waiting, due > func.now()).label("scheduled"),
    ).where(task.status.in_(["pending", "processing", "retry"]))
    return dict((await db.execute(stmt)).mappings().one())


async def oldest_callback_delay(db: AsyncSession) -> int:
    # next_attempt_at 同时包含正常退避和正在投递的租约，不把尚未到期的事件算作积压。
    oldest = (
        select(func.extract("epoch", func.now() - WebhookEvent.next_attempt_at))
        .where(
            WebhookEvent.finished_at.is_(None),
            WebhookEvent.next_attempt_at <= func.now(),
        )
        .order_by(WebhookEvent.next_attempt_at, WebhookEvent.id)
        .limit(1)
    )
    return int(await db.scalar(oldest) or 0)


async def callback_counts(db: AsyncSession):
    pending = WebhookEvent.finished_at.is_(None)
    failed = WebhookEvent.last_error.is_not(None)
    query = select(
        func.count().filter(pending).label("pending"),
        func.count().filter(~pending, failed).label("failed"),
        func.count(WebhookEvent.task_id.distinct()).filter(pending).label("pending_tasks"),
        func.count(WebhookEvent.task_id.distinct()).filter(~pending, failed).label("failed_tasks"),
    ).where(or_(pending, failed))
    return dict((await db.execute(query)).mappings().one())


async def get_smtp_health(db: AsyncSession) -> list[dict]:
    """仅计算每个配置最近 100 条有确定结果的投递，部分拒收不算全部成功。"""
    recent = (
        select(EmailTask.id, EmailTask.status)
        .where(
            EmailTask.smtp_config_id == SmtpConfig.id,
            EmailTask.status.in_(["sent", "failed", "partial"]),
        )
        .order_by(
            func.coalesce(EmailTask.sent_at, EmailTask.processing_at, EmailTask.created_at).desc(),
            EmailTask.id.desc(),
        )
        .limit(100)
        .lateral()
    )
    day = usage_in_window(func.now() - text("interval '24 hours'"))
    hour = usage_in_window(func.now() - text("interval '1 hour'"))
    usage = (
        select(func.count().filter(hour).label("used_hour"), func.count().label("used_day"))
        .where(EmailTask.smtp_config_id == SmtpConfig.id, day)
        .lateral()
    )
    stmt = (
        select(
            SmtpConfig.id,
            SmtpConfig.project_id,
            Project.name.label("project"),
            SmtpConfig.max_per_hour,
            SmtpConfig.max_per_day,
            usage.c.used_hour,
            usage.c.used_day,
            SmtpConfig.name,
            SmtpConfig.host,
            SmtpConfig.from_email,
            func.count(recent.c.id).label("total"),
            func.count().filter(recent.c.status == "sent").label("success"),
            func.count().filter(recent.c.status == "failed").label("failed"),
        )
        .select_from(SmtpConfig)
        .join(Project, Project.id == SmtpConfig.project_id)
        .join(usage, true())
        .outerjoin(recent, true())
        .where(SmtpConfig.is_active.is_(True))
        .group_by(SmtpConfig.id, Project.id, usage.c.used_hour, usage.c.used_day)
        .order_by(Project.name, SmtpConfig.name, SmtpConfig.id)
    )
    result = await db.execute(stmt)
    return [
        {
            "id": str(row.id),
            "name": row.name or row.host,
            "project": row.project,
            "project_id": str(row.project_id),
            "max_per_hour": row.max_per_hour,
            "max_per_day": row.max_per_day,
            "used_hour": row.used_hour,
            "used_day": row.used_day,
            "host": row.host,
            "from_email": row.from_email,
            "total": row.total,
            "success": row.success,
            "failed": row.failed,
            "success_rate": round(row.success / row.total * 100, 1) if row.total > 0 else None,
        }
        for row in result.all()
    ]


# 本服务为单进程部署，缓存只存后台共享的固定维度，不缓存项目 API 或 ORM 实例。
# 每个引擎/维度使用独立的锁，并发访问只产生一次查询。
_snapshots = WeakKeyDictionary()


async def _snapshot(db, key, load, ttl=5):
    entries = _snapshots.setdefault(db.get_bind(), {})
    entry = entries.setdefault(key, {"lock": asyncio.Lock(), "expires": 0})
    async with entry["lock"]:
        if time.monotonic() >= entry["expires"]:
            value = await load()
            entry["data"] = value, datetime.now(timezone.utc)
            entry["expires"] = time.monotonic() + ttl
        return entry["data"]


async def queue_snapshot(db):
    return await _snapshot(db, "queue", lambda: get_queue_depth(db))


async def trend_snapshot(db, period, project_id=None):
    if project_id:
        return await get_trend(db, period, project_id), datetime.now(timezone.utc)
    return await _snapshot(db, ("trend", period), lambda: get_trend(db, period), ttl=15)


async def dashboard_snapshot(db, period):
    async def load():
        return {
            "overview": await get_overview(db),
            "callbacks": await callback_counts(db),
            "unresolved": await db.scalar(
                select(func.count()).select_from(EmailTask).where(EmailTask.status == "uncertain")
            ),
            "health": await get_smtp_health(db),
            "recent": await get_recent_failures(db, limit=6),
        }

    snapshot, updated = await _snapshot(db, "dashboard", load)
    ranking, _ = await _snapshot(
        db, ("ranking", period), lambda: get_project_ranking(db, 6, period=period)
    )
    queue, queue_time = await queue_snapshot(db)
    return {
        **snapshot,
        "updated": updated,
        "ranking": ranking,
        "queue": queue,
        "queue_time": queue_time,
    }
