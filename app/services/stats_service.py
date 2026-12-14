import uuid

from sqlalchemy import func, or_, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ..models.email_task import EmailTask
from ..models.project import Project
from ..models.smtp_config import SmtpConfig


async def get_overview(db: AsyncSession, project_id: uuid.UUID | None = None) -> dict:
    """保留按创建时间分组的任务状态，另按实际投递时间计算成功量。"""
    starts = {
        key: func.date_trunc(unit, func.now())
        for key, unit in (("today", "day"), ("week", "week"), ("month", "month"))
    }
    columns = []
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
        columns.append(
            func.count()
            .filter(EmailTask.sent_at >= start, EmailTask.status == "sent")
            .label(f"{period}_sent_in_period")
        )
    earliest = func.least(starts["week"], starts["month"])
    stmt = (
        select(*columns)
        .select_from(EmailTask)
        .where(or_(EmailTask.created_at >= earliest, EmailTask.sent_at >= earliest))
    )
    if project_id:
        stmt = stmt.where(EmailTask.project_id == project_id)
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
            COUNT(t.id) FILTER (WHERE t.status = 'failed') AS failed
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
        }
        for row in result.all()
    ]


async def get_project_ranking(db: AsyncSession, limit: int = 10) -> list[dict]:
    stmt = (
        select(
            Project.name,
            func.count(EmailTask.id).label("total"),
            func.count().filter(EmailTask.status == "sent").label("success"),
        )
        .join(EmailTask, EmailTask.project_id == Project.id)
        .group_by(Project.id, Project.name)
        .order_by(text("2 DESC"))
        .limit(limit)
    )
    result = await db.execute(stmt)
    return [{"name": row.name, "total": row.total, "success": row.success} for row in result.all()]


async def get_recent_failures(db: AsyncSession, limit: int = 20) -> list[EmailTask]:
    stmt = (
        select(EmailTask)
        .options(
            load_only(
                EmailTask.to_addrs,
                EmailTask.subject,
                EmailTask.error,
                EmailTask.status,
                EmailTask.created_at,
            )
        )
        .where(EmailTask.status.in_(["failed", "partial", "uncertain"]))
        .order_by(EmailTask.created_at.desc())
        .limit(limit)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_queue_depth(db: AsyncSession) -> dict[str, int]:
    stmt = select(EmailTask.status, func.count().label("count")).group_by(EmailTask.status)
    result = await db.execute(stmt)
    return {row.status: row.count for row in result.all()}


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
    stmt = (
        select(
            SmtpConfig.id,
            SmtpConfig.name,
            SmtpConfig.host,
            SmtpConfig.from_email,
            func.count(recent.c.id).label("total"),
            func.count().filter(recent.c.status == "sent").label("success"),
            func.count().filter(recent.c.status == "failed").label("failed"),
        )
        .select_from(SmtpConfig)
        .outerjoin(recent, true())
        .where(SmtpConfig.is_active.is_(True))
        .group_by(SmtpConfig.id, SmtpConfig.name, SmtpConfig.host, SmtpConfig.from_email)
    )
    result = await db.execute(stmt)
    return [
        {
            "id": str(row.id),
            "name": row.name or row.host,
            "host": row.host,
            "from_email": row.from_email,
            "total": row.total,
            "success": row.success,
            "failed": row.failed,
            "success_rate": round(row.success / row.total * 100, 1) if row.total > 0 else 0,
        }
        for row in result.all()
    ]
