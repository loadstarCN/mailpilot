import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone

from aiosmtplib.errors import (
    SMTPConnectTimeoutError,
    SMTPRecipientsRefused,
    SMTPResponseException,
    SMTPServerDisconnected,
)
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..core.outbound import post_webhook
from ..db import session as db_session
from ..email_renderer.engine import render_email_template
from ..models.email_task import EmailTask
from ..models.project import Project
from ..models.smtp_config import SmtpConfig
from ..services.smtp_service import RateLimitExceeded, check_rate_limit
from .events import SendEvent, event_bus
from .retry import schedule_retry_or_fail
from .sender import refusal_details, send_email
from .state import worker_state

logger = logging.getLogger(__name__)


async def fetch_next_task(db: AsyncSession) -> EmailTask | None:
    now = func.now()
    candidate = (
        select(EmailTask.id)
        .join(Project, EmailTask.project_id == Project.id)
        .where(
            Project.is_active.is_(True),
            EmailTask.status.in_(["pending", "retry"]),
            or_(EmailTask.next_retry_at.is_(None), EmailTask.next_retry_at <= now),
            or_(EmailTask.scheduled_at.is_(None), EmailTask.scheduled_at <= now),
        )
        .order_by(EmailTask.priority.desc(), EmailTask.created_at.asc(), EmailTask.id)
        .limit(1)
        .with_for_update(skip_locked=True, of=EmailTask)
    )
    task = (
        await db.execute(
            update(EmailTask)
            .where(EmailTask.id.in_(candidate))
            .values(
                status="processing",
                processing_at=now,
                claim_id=uuid.uuid4(),
                delivery_started_at=None,
            )
            .returning(EmailTask)
        )
    ).scalar_one_or_none()
    await db.commit()
    return task


async def recover_stale_tasks(db: AsyncSession) -> None:
    """SMTP 有整体超时，租约比最长发送时间更长。绝不盲目重发结果不明的邮件。"""
    stale = update(EmailTask).where(
        EmailTask.status == "processing",
        or_(
            EmailTask.processing_at.is_(None),
            EmailTask.processing_at < func.now() - text("interval '5 minutes'"),
        ),
    )
    await db.execute(
        stale.where(
            EmailTask.claim_id.is_not(None), EmailTask.delivery_started_at.is_(None)
        ).values(status="retry", error="领取超时，尚未发送", claim_id=None, next_retry_at=None)
    )
    uncertain = await db.execute(
        stale.values(
            status="uncertain",
            claim_id=None,
            delivery_started_at=func.coalesce(EmailTask.delivery_started_at, func.now()),
            error="投递结果未写回，请核对 SMTP 记录后处理",
        )
    )
    await db.commit()
    if uncertain.rowcount:
        logger.warning("存在待核实的 SMTP 投递，共 %s 条", uncertain.rowcount)


async def _reserve(db: AsyncSession, task: EmailTask) -> SmtpConfig | None:
    """在配置行锁下检查并预留两个窗口的额度。事务提交后才允许连接 SMTP。"""
    config_id = task.requested_smtp_id or task.smtp_config_id
    stmt = select(SmtpConfig).where(
        SmtpConfig.project_id == task.project_id,
        SmtpConfig.is_active.is_(True),
        SmtpConfig.id == config_id if config_id else SmtpConfig.is_default.is_(True),
    )
    config = (await db.execute(stmt.with_for_update())).scalar_one_or_none()
    if not config:
        raise ValueError("指定的 SMTP 配置不可用" if config_id else "没有可用的默认 SMTP 配置")
    try:
        await check_rate_limit(db, config.id)
    except RateLimitExceeded as exc:
        task.status = "retry"
        task.claim_id = None
        task.next_retry_at = exc.retry_after
        task.error = str(exc)
        await db.commit()
        return None
    task.smtp_config_id = config.id
    task.delivery_started_at = datetime.now(timezone.utc)
    task.next_retry_at = None
    await db.commit()
    return config


async def _finish(task_id, claim_id, project_name, error, refused, uncertain=False):
    async with db_session.async_session_maker() as db:
        task = await db.get(EmailTask, task_id, with_for_update=True)
        if not task or task.status != "processing" or task.claim_id != claim_id:
            logger.warning("任务已不属于本次领取，跳过回写 task=%s", task_id)
            return
        task.claim_id = None
        task.rejected_recipients = refused or None
        if uncertain:
            task.status = "uncertain"
            task.error = error
            await db.commit()
        elif error is not None:
            task.delivery_started_at = None
            if refused and any(reply["code"] >= 500 for reply in refused.values()):
                # 对方已明确拒绝整封邮件，不能在下一次尝试中自动重放永久拒收。
                task.status = "failed"
                task.error = error
                task.retry_count += 1
                task.next_retry_at = None
                await db.commit()
            else:
                await schedule_retry_or_fail(db, task, error)
        else:
            task.sent_at = datetime.now(timezone.utc)
            task.status = "partial" if refused else "sent"
            task.error = f"{len(refused)} 个收件人被拒收" if refused else None
            await db.commit()

    await event_bus.publish(
        SendEvent(
            task_id=str(task_id),
            project_name=project_name,
            to=task.to_addrs[0] if task.to_addrs else "",
            subject=task.subject,
            status=task.status,
            error=task.error,
        )
    )
    if task.webhook_url and task.status != "retry":
        args = (task.webhook_url, str(task_id), task.status, task.error)
        if _callbacks is None:
            await _notify_webhook(*args)
        else:
            try:
                _callbacks.put_nowait(args)
            except asyncio.QueueFull:
                logger.warning("回调队列已满，放弃回调 task=%s", task_id)


async def process_task(task_id, claim_id=None) -> None:
    """领取、SMTP、回写三段分离，网络请求期间不占用数据库连接。"""
    worker_state.active_count += 1
    error = None
    refused = None
    project_name = ""
    uncertain = False
    submitting = False
    try:
        try:
            async with db_session.async_session_maker() as db:
                task = await db.get(EmailTask, task_id, with_for_update=True)
                if not task or task.status != "processing" or task.delivery_started_at is not None:
                    return
                if not task.claim_id or (claim_id is not None and task.claim_id != claim_id):
                    return
                claim_id = task.claim_id
                project = await db.get(Project, task.project_id, with_for_update={"read": True})
                if not project or not project.is_active:
                    task.status = "retry"
                    task.claim_id = None
                    task.error = "项目已停用，等待恢复"
                    await db.commit()
                    return
                project_name = project.name
                if task.template_id and task.body_html is None and task.body_text is None:
                    # 只为升级前未保存快照的旧任务渲染一次。
                    task.subject, task.body_html, task.body_text = await render_email_template(
                        db,
                        task.project_id,
                        task.template_id,
                        task.template_vars or {},
                        created_at=task.created_at,
                    )
                config = await _reserve(db, task)
                if config is None:
                    return

            submitting = True
            refused = await send_email(
                config,
                task.to_addrs,
                task.subject,
                body_html=task.body_html,
                body_text=task.body_text,
                cc_addrs=task.cc_addrs,
                bcc_addrs=task.bcc_addrs,
                reply_to=task.reply_to,
                task_id=task_id,
            )
        except Exception as exc:
            if claim_id is None:
                raise
            # 异常可能没有消息（如 Fernet InvalidToken），不可用字符串真假表示发送结果。
            if isinstance(exc, SQLAlchemyError):
                error = "数据库操作失败"
            elif isinstance(exc, SMTPRecipientsRefused):
                refused = refusal_details({reply.recipient: reply for reply in exc.recipients})
                error = "全部收件人被拒收"
            elif isinstance(exc, SMTPConnectTimeoutError):
                error = "SMTP 连接超时"
            elif isinstance(exc, SMTPResponseException):
                error = f"SMTP 返回 {exc.code}（{type(exc).__name__}）"
            elif submitting and isinstance(exc, (SMTPServerDisconnected, TimeoutError)):
                uncertain = True
                error = f"SMTP 响应中断，投递结果待核实（{type(exc).__name__}）"
            else:
                error = (str(exc).strip().replace("\x00", "") or type(exc).__name__)[:1000]
            logger.error("发送失败 task=%s, reason=%s", task_id, type(exc).__name__)
        await _finish(task_id, claim_id, project_name, error, refused, uncertain)
    finally:
        worker_state.active_count -= 1


async def _notify_webhook(url: str, task_id: str, status: str, error: str | None = None) -> None:
    try:
        async with asyncio.timeout(10):
            code = await post_webhook(url, {"task_id": task_id, "status": status, "error": error})
        if not 200 <= code < 300:
            logger.warning("回调失败 task=%s, HTTP %s", task_id, code)
    except Exception as exc:
        logger.warning("回调失败 task=%s, reason=%s", task_id, type(exc).__name__)


_callbacks: asyncio.Queue | None = None


async def _webhook_worker(queue: asyncio.Queue) -> None:
    while True:
        args = await queue.get()
        try:
            await _notify_webhook(*args)
        finally:
            queue.task_done()


async def _run_claim(task_id, claim_id):
    try:
        await process_task(task_id, claim_id)
    except Exception as exc:
        logger.error("处理任务异常，等待租约恢复 task=%s, reason=%s", task_id, type(exc).__name__)


async def worker_loop() -> None:
    global _callbacks
    worker_state.running = True
    worker_state.started_at = time.time()
    worker_state.last_poll = None
    active: set[asyncio.Task] = set()
    _callbacks = asyncio.Queue(maxsize=512)
    callbacks = [asyncio.create_task(_webhook_worker(_callbacks)) for _ in range(2)]
    next_recovery = 0
    try:
        while worker_state.running:
            # 以已创建且未结束的任务计数，不依赖子协程何时开始执行。
            if len(active) >= settings.worker_concurrency:
                await asyncio.wait(
                    active,
                    return_when=asyncio.FIRST_COMPLETED,
                    timeout=settings.worker_poll_interval,
                )
                continue
            try:
                async with db_session.async_session_maker() as db:
                    if time.monotonic() >= next_recovery:
                        await recover_stale_tasks(db)
                        next_recovery = time.monotonic() + 30
                    task = await fetch_next_task(db)
                worker_state.last_poll = time.monotonic()
                if task:
                    job = asyncio.create_task(_run_claim(task.id, task.claim_id))
                    active.add(job)
                    job.add_done_callback(active.discard)
                else:
                    await asyncio.sleep(settings.worker_poll_interval)
            except Exception as exc:
                logger.error("Worker 循环异常: %s", type(exc).__name__)
                await asyncio.sleep(settings.worker_poll_interval)
    finally:
        worker_state.running = False
        # 有限等待已领取任务。中途被取消的发送由租约恢复为“待核实”。
        if active:
            _, pending = await asyncio.wait(active, timeout=20)
            for job in pending:
                job.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        try:
            await asyncio.wait_for(_callbacks.join(), timeout=10)
        except TimeoutError:
            logger.warning("停机时回调队列未完全排空")
        for job in callbacks:
            job.cancel()
        await asyncio.gather(*callbacks, return_exceptions=True)
        _callbacks = None
