import uuid
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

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
) -> EmailTask:
    task = EmailTask(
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
        stmt = stmt.where(EmailTask.project_id == project_id)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def list_tasks(
    db: AsyncSession,
    project_id: uuid.UUID | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[EmailTask], int]:
    # 列表只显示摘要，不批量读取正文快照、变量或附件。
    stmt = select(EmailTask).options(
        defer(EmailTask.body_html),
        defer(EmailTask.body_text),
        defer(EmailTask.template_vars),
        defer(EmailTask.attachments),
    )
    count_stmt = select(func.count(EmailTask.id))

    if project_id:
        stmt = stmt.where(EmailTask.project_id == project_id)
        count_stmt = count_stmt.where(EmailTask.project_id == project_id)
    if status:
        stmt = stmt.where(EmailTask.status == status)
        count_stmt = count_stmt.where(EmailTask.status == status)

    total = (await db.execute(count_stmt)).scalar() or 0

    stmt = stmt.order_by(EmailTask.created_at.desc(), EmailTask.id.desc())
    stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(stmt)

    return list(result.scalars().all()), total


async def _transition(
    db: AsyncSession,
    task_id: uuid.UUID,
    project_id: uuid.UUID | None,
    allowed: tuple[str, ...],
    **values,
) -> bool:
    # 与 Worker 的领取互斥。状态检查和写入在同一条 UPDATE 中完成。
    stmt = update(EmailTask).where(EmailTask.id == task_id, EmailTask.status.in_(allowed))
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


async def retry_task(
    db: AsyncSession, task_id: uuid.UUID, project_id: uuid.UUID | None = None
) -> tuple[bool, str]:
    if not await _transition(
        db,
        task_id,
        project_id,
        ("failed",),
        status="pending",
        retry_count=0,
        next_retry_at=None,
        processing_at=None,
        delivery_started_at=None,
        claim_id=None,
        rejected_recipients=None,
        error=None,
    ):
        return False, "任务不存在或状态不允许重试"
    return True, "已重新加入队列"


async def retry_rejected(
    db: AsyncSession, task_id: uuid.UUID, project_id: uuid.UUID | None = None
) -> uuid.UUID | None:
    """仅补发部分拒收中的临时错误。锁定原任务，重复提交返回同一个补发任务。"""
    stmt = select(EmailTask).where(EmailTask.id == task_id, EmailTask.status == "partial")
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
