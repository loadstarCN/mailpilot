import uuid
from datetime import datetime

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from ..db.search_indexes import ADDRESS_INDEX
from ..models.delivery import WebhookEvent
from ..models.email_task import EmailTask


async def create_task(
    db: AsyncSession,
    project_id: uuid.UUID,
    *,
    to_addrs: list[str],
    subject: str,
    cc_addrs: list[str] | None = None,
    bcc_addrs: list[str] | None = None,
    reply_to: str | None = None,
    body_html: str | None = None,
    body_text: str | None = None,
    template_id: str | None = None,
    template_vars: dict | None = None,
    attachments: list | None = None,
    priority: int = 0,
    max_retries: int = 3,
    smtp_config_id: uuid.UUID | None = None,
    webhook_url: str | None = None,
    scheduled_at: datetime | None = None,
    task_id: uuid.UUID | None = None,
) -> EmailTask:
    task = EmailTask(
        id=task_id,
        project_id=project_id,
        smtp_config_id=smtp_config_id,
        requested_smtp_id=smtp_config_id,
        to_addrs=to_addrs,
        cc_addrs=cc_addrs,
        bcc_addrs=bcc_addrs,
        reply_to=reply_to,
        subject=subject,
        body_html=body_html,
        body_text=body_text,
        template_id=template_id,
        template_vars=template_vars,
        attachments=attachments,
        priority=priority,
        max_retries=max_retries,
        webhook_url=webhook_url,
        scheduled_at=scheduled_at,
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return task


async def get_task(
    db: AsyncSession, task_id: uuid.UUID, project_id: uuid.UUID | None = None
) -> EmailTask | None:
    stmt = select(EmailTask).where(EmailTask.id == task_id)
    if project_id:
        stmt = stmt.where(EmailTask.project_id == project_id).options(*_summary_options())
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


def _summary_options():
    return tuple(
        defer(field)
        for field in (
            EmailTask.body_html,
            EmailTask.body_text,
            EmailTask.template_vars,
            EmailTask.attachments,
            EmailTask.attempt_history,
            EmailTask.webhook_url,
        )
    )


async def list_tasks(
    db: AsyncSession,
    project_id: uuid.UUID | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
    *,
    task_id: uuid.UUID | None = None,
    recipient: str | None = None,
    subject: str | None = None,
    since: datetime | None = None,
    before: datetime | None = None,
) -> tuple[list[EmailTask], int]:
    # 列表只显示摘要，不批量读取正文快照、变量或附件。
    stmt = select(EmailTask).options(*_summary_options())
    filters = []
    if task_id:
        filters.append(EmailTask.id == task_id)
    if project_id:
        filters.append(EmailTask.project_id == project_id)
    if status == "exceptions":
        filters.append(EmailTask.status.in_(["failed", "partial", "uncertain"]))
    elif status in ("callback_pending", "callback_failed"):
        events = select(WebhookEvent.id).where(WebhookEvent.task_id == EmailTask.id)
        if status == "callback_pending":
            events = events.where(WebhookEvent.finished_at.is_(None))
        else:
            events = events.where(
                WebhookEvent.finished_at.is_not(None), WebhookEvent.last_error.is_not(None)
            )
        filters.append(events.exists())
    elif status:
        filters.append(EmailTask.status == status)
    if recipient:
        # 按字面量搜索，用户输入的 % 和 _ 不扩展为通配符。
        if await db.scalar(ADDRESS_INDEX):
            addresses = func.mp_addresses_v1(
                EmailTask.to_addrs, EmailTask.cc_addrs, EmailTask.bcc_addrs
            )
            filters.append(addresses.icontains(recipient, autoescape=True))
        else:
            filters.append(
                or_(
                    *(
                        func.array_to_string(column, "\n").icontains(recipient, autoescape=True)
                        for column in (EmailTask.to_addrs, EmailTask.cc_addrs, EmailTask.bcc_addrs)
                    )
                )
            )
    if subject:
        filters.append(EmailTask.subject.icontains(subject, autoescape=True))
    if since:
        filters.append(EmailTask.created_at >= since)
    if before:
        filters.append(EmailTask.created_at < before)
    sort_time = EmailTask.outcome_time() if status == "exceptions" else EmailTask.created_at
    order = (sort_time.desc(), EmailTask.id.desc())
    offset = (page - 1) * page_size
    count = select(func.count()).select_from(EmailTask).where(*filters)
    if recipient or subject:
        # 子串过滤只做一次。窗口计数只缓存编号和排序时间，当前页再读取摘要。
        matches = (
            select(EmailTask.id, sort_time.label("time"), func.count().over().label("total"))
            .where(*filters)
            .order_by(*order)
            .offset(offset)
            .limit(page_size)
            .subquery()
        )
        page_query = (
            stmt.add_columns(matches.c.total)
            .join(matches, matches.c.id == EmailTask.id)
            .order_by(matches.c.time.desc(), matches.c.id.desc())
        )
        rows = (await db.execute(page_query)).all()
        if rows:
            return [row[0] for row in rows], rows[0][1]
        return [], (await db.scalar(count) or 0) if offset else 0

    total = await db.scalar(count) or 0
    result = await db.execute(stmt.where(*filters).order_by(*order).offset(offset).limit(page_size))
    return list(result.scalars().all()), total


async def _transition(
    db: AsyncSession,
    task_id: uuid.UUID,
    project_id: uuid.UUID | None,
    allowed: tuple[str, ...],
    *,
    expected_round: int | None = None,
    **values,
) -> bool:
    # 与 Worker 的领取互斥。状态检查和写入在同一条 UPDATE 中完成。
    stmt = update(EmailTask).where(EmailTask.id == task_id, EmailTask.status.in_(allowed))
    if expected_round is not None:
        stmt = stmt.where(EmailTask.delivery_round == expected_round)
    if values["status"] == "pending":
        # 已生成子任务的原件不能再整封重放。
        stmt = stmt.where(EmailTask.retry_task_id.is_(None))
    if project_id is not None:
        stmt = stmt.where(EmailTask.project_id == project_id)
    changed = (await db.execute(stmt.values(**values).returning(EmailTask.id))).scalar_one_or_none()
    await db.commit()
    return changed is not None


async def cancel_task(
    db: AsyncSession, task_id: uuid.UUID, project_id: uuid.UUID | None = None
) -> tuple[bool, str]:
    if not await _transition(
        db,
        task_id,
        project_id,
        ("pending", "retry"),
        status="cancelled",
        next_retry_at=None,
    ):
        return False, "任务不存在或已不在等待队列，无法取消"
    return True, "已取消"


class StaleRound(Exception):
    """客户端展示的投递轮次已经过期。"""


async def retry_task(
    db: AsyncSession,
    task_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
    *,
    expected_round: int = 1,
) -> tuple[bool, str]:
    if not await _transition(
        db,
        task_id,
        project_id,
        ("failed",),
        expected_round=expected_round,
        status="pending",
        queued_at=func.now(),
        # 显式指定始终由 requested_smtp_id 保护。新一轮隐式选路重新查默认通道。
        smtp_config_id=None,
        bound_smtp_id=None,
        delivery_round=EmailTask.delivery_round + 1,
        retry_count=0,
        next_retry_at=None,
        processing_at=None,
        reserved_at=None,
        result_at=None,
        smtp_name=None,
        smtp_from=None,
        smtp_message_id=None,
        delivery_started_at=None,
        claim_id=None,
        rejected_recipients=None,
        error=None,
    ):
        query = select(EmailTask.delivery_round).where(EmailTask.id == task_id)
        if project_id is not None:
            query = query.where(EmailTask.project_id == project_id)
        current = await db.scalar(query)
        if current is not None and current != expected_round:
            raise StaleRound
        return False, "任务不存在或状态不允许重试"
    return True, "已重新加入队列"


async def retry_rejected(
    db: AsyncSession, task_id: uuid.UUID, project_id: uuid.UUID | None = None
) -> uuid.UUID | None:
    """部分或全部拒收时只补发临时错误。锁定原任务，重复提交返回同一个补发任务。"""
    stmt = select(EmailTask).where(
        EmailTask.id == task_id, EmailTask.status.in_(["partial", "failed"])
    )
    if project_id is not None:
        stmt = stmt.where(EmailTask.project_id == project_id)
    task = await db.scalar(stmt.with_for_update().execution_options(populate_existing=True))
    if task is None:
        return None
    if task.retry_task_id:
        return task.retry_task_id
    # 外键删除时会置空。即使还保留原请求的 UUID，也不能创建一个无通道的补发任务。
    target = task.smtp_config_id
    if not target or (task.requested_smtp_id and task.requested_smtp_id != target):
        return None
    refused = task.temporary_refusals

    def subset(addresses):
        return [address for address in addresses or [] if address in refused]

    to, cc, bcc = subset(task.to_addrs), subset(task.cc_addrs), subset(task.bcc_addrs)
    if not (to or cc or bcc):
        return None
    # 保留收件人角色，不能将密送地址挪到 To。沿用快照、发信通道和项目。
    task.retry_task_id = uuid.uuid4()
    retry = EmailTask(
        id=task.retry_task_id,
        project_id=task.project_id,
        requested_smtp_id=target,
        smtp_config_id=task.smtp_config_id,
        to_addrs=to,
        cc_addrs=cc or None,
        bcc_addrs=bcc or None,
        subject=task.subject,
        body_html=task.body_html,
        body_text=task.body_text,
        template_id=task.template_id,
        template_vars=task.template_vars,
        reply_to=task.reply_to,
        priority=task.priority,
        max_retries=task.max_retries,
        webhook_url=task.webhook_url,
        attachments=task.attachments,
    )
    db.add(retry)
    await db.commit()
    return retry.id


async def webhook_history(db: AsyncSession, task_id: uuid.UUID, *, before_round=None, state=""):
    stmt = select(WebhookEvent).where(WebhookEvent.task_id == task_id)
    if before_round is not None:
        stmt = stmt.where(WebhookEvent.delivery_round < before_round)
    if state == "callback_failed":
        stmt = stmt.where(
            WebhookEvent.finished_at.is_not(None), WebhookEvent.last_error.is_not(None)
        )
    elif state == "callback_pending":
        stmt = stmt.where(WebhookEvent.finished_at.is_(None))
    result = await db.scalars(stmt.order_by(WebhookEvent.delivery_round.desc()).limit(21))
    return result.all()
