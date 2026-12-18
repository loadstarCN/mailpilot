import asyncio
import logging
import time
import uuid
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from typing import NamedTuple

from aiosmtplib.errors import (
    SMTPConnectTimeoutError,
    SMTPNotSupported,
    SMTPRecipientsRefused,
    SMTPResponseException,
)
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from ..config import settings
from ..core.outbound import InvalidDestination, post_webhook
from ..db import session as db_session
from ..email_renderer.engine import render_email_template
from ..models.email_task import EmailTask
from ..models.project import Project
from ..models.smtp_config import SmtpConfig
from ..services.smtp_service import RateLimitExceeded, check_rate_limit
from . import webhooks
from .events import SendEvent, event_bus
from .retry import schedule_retry_or_fail
from .sender import message_id, refusal_details, send_email
from .smtp_transport import BeforeDataFailure
from .state import worker_state

logger = logging.getLogger(__name__)


class TaskClaim(NamedTuple):
    id: uuid.UUID
    claim_id: uuid.UUID


async def fetch_next_task(db: AsyncSession) -> TaskClaim | None:
    """领取只返回编号。正文等到实际处理时，在核对领取资格的事务中读取。"""
    now = func.now()
    # 大量远期定时任务时，优先级索引上的 LIMIT 1 仍可能遍历整个队列。
    # 无关联子查询让数据库先从到期时间索引取最小值，空闲时跳过优先级扫描。
    earliest = (
        select(EmailTask.due_at())
        .where(text("email_tasks.status IN ('pending', 'retry')"))
        .order_by(EmailTask.due_at())
        .limit(1)
        .correlate(None)
        .scalar_subquery()
    )
    candidate = (
        select(EmailTask.id)
        .join(Project, EmailTask.project_id == Project.id)
        .where(
            earliest <= now,
            Project.is_active.is_(True),
            EmailTask.status.in_(["pending", "retry"]),
            EmailTask.due_at() <= now,
        )
        .order_by(EmailTask.priority.desc(), EmailTask.created_at.asc(), EmailTask.id)
        .limit(1)
        .with_for_update(skip_locked=True, of=EmailTask)
        .suffix_with("FOR SHARE OF projects SKIP LOCKED")
    )
    task = (
        await db.execute(
            update(EmailTask)
            .where(EmailTask.id.in_(candidate))
            .values(
                status="processing",
                processing_at=now,
                claim_id=uuid.uuid4(),
                reserved_at=None,
                delivery_started_at=None,
                result_at=None,
                smtp_message_id=None,
                smtp_name=None,
                smtp_from=None,
            )
            .returning(EmailTask.id, EmailTask.claim_id)
        )
    ).one_or_none()
    await db.commit()
    return TaskClaim(*task) if task else None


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
        ).values(
            status="retry",
            error="领取超时，尚未发送",
            claim_id=None,
            next_retry_at=None,
            reserved_at=None,
        )
    )
    uncertain = await db.execute(
        stale.values(
            status="uncertain",
            claim_id=None,
            result_at=func.now(),
            delivery_started_at=func.coalesce(EmailTask.delivery_started_at, func.now()),
            error="投递结果未写回，请核对 SMTP 记录后处理",
        ).returning(
            EmailTask.id,
            EmailTask.status,
            EmailTask.error,
            EmailTask.delivery_round,
            EmailTask.webhook_url,
        )
    )
    records = uncertain.all()
    for task in records:
        webhooks.enqueue(db, task)
    await db.commit()
    if records:
        logger.warning("存在待核实的 SMTP 投递，共 %s 条", len(records))
        if _dispatcher:
            _dispatcher.wake.set()


async def _reserve(db: AsyncSession, task: EmailTask) -> SmtpConfig | None:
    """在配置行锁下检查并预留两个窗口的额度。事务提交后才允许连接 SMTP。"""
    config_id = task.requested_smtp_id or task.bound_smtp_id or task.smtp_config_id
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
    task.bound_smtp_id = config.id
    task.reserved_at = datetime.now(timezone.utc)
    task.smtp_message_id = message_id(task.id, config.from_email)
    task.smtp_name = config.name or config.host
    task.smtp_from = config.from_email
    task.next_retry_at = None
    await db.commit()
    return config


async def _begin_data(task_id: uuid.UUID, claim_id: uuid.UUID, refused: dict) -> None:
    """最后一次校验租约。落库后才将 DATA 交给 SMTP 库。"""
    async with db_session.async_session_maker() as db:
        marked = await db.scalar(
            update(EmailTask)
            .where(
                EmailTask.id == task_id,
                EmailTask.status == "processing",
                EmailTask.claim_id == claim_id,
                EmailTask.reserved_at.is_not(None),
                EmailTask.delivery_started_at.is_(None),
            )
            .values(delivery_started_at=func.now(), rejected_recipients=refused or None)
            .returning(EmailTask.id)
        )
        if not marked:
            raise BeforeDataFailure("任务已失去领取资格")
        await db.commit()


async def _finish(
    task_id, claim_id, project_name, error, refused, uncertain=False, permanent=False
):
    async with db_session.async_session_maker() as db:
        task = await db.get(
            EmailTask,
            task_id,
            with_for_update=True,
            options=(
                defer(EmailTask.body_html),
                defer(EmailTask.body_text),
                defer(EmailTask.template_vars),
                defer(EmailTask.attachments),
            ),
        )
        if not task or task.status != "processing" or task.claim_id != claim_id:
            logger.warning("任务已不属于本次领取，跳过回写 task=%s", task_id)
            return
        task.claim_id = None
        task.rejected_recipients = refused or None
        task.result_at = datetime.now(timezone.utc)
        if error is not None:
            # 仅保存有限的历史摘要，正文、凭据和收件地址不进记录。
            attempts = task.attempt_history or []
            task.attempt_history = attempts[-19:] + [
                {
                    "at": task.result_at.isoformat(),
                    "round": task.delivery_round,
                    "data_at": task.delivery_started_at.isoformat()
                    if task.delivery_started_at
                    else None,
                    "smtp": task.smtp_name,
                    "smtp_id": str(task.bound_smtp_id) if task.bound_smtp_id else None,
                    "message_id": task.smtp_message_id,
                    "error": error,
                }
            ]
        if uncertain:
            task.status = "uncertain"
            task.error = error
        elif error is not None:
            task.delivery_started_at = None
            if permanent:
                # 对方已明确拒绝整封邮件，不能在下一次尝试中自动重放永久拒收。
                task.status = "failed"
                task.error = error
                task.retry_count += 1
                task.next_retry_at = None
            else:
                await schedule_retry_or_fail(db, task, error, commit=False)
        else:
            task.sent_at = task.result_at
            task.status = "partial" if refused else "sent"
            task.error = f"{len(refused)} 个收件人被拒收" if refused else None
        event_id = webhooks.enqueue(db, task)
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
    if event_id:
        if _dispatcher:
            _dispatcher.wake.set()
        else:
            # 独立运行单次任务时同样使用持久化事件及领取规则。
            await webhooks.dispatch_one(_notify_webhook, event_id)


async def process_task(task_id, claim_id=None) -> None:
    """领取、SMTP、回写三段分离，网络请求期间不占用数据库连接。"""
    worker_state.active_count += 1
    error = None
    refused = {}
    project_name = ""
    uncertain = False
    permanent = False
    submitting = False

    async def before_data():
        nonlocal submitting
        await _begin_data(task_id, claim_id, refused)
        submitting = True

    cleanup = AsyncExitStack()
    try:
        try:
            async with db_session.async_session_maker() as db:
                task = await db.get(EmailTask, task_id, with_for_update=True)
                if (
                    not task
                    or task.status != "processing"
                    or task.reserved_at is not None
                    or task.delivery_started_at is not None
                ):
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
                # 同轮只过滤明确永久拒收的地址，临时错误仍可自动重试。
                refused.update(
                    {
                        address: reply
                        for address, reply in (task.rejected_recipients or {}).items()
                        if 500 <= reply["code"] < 600
                    }
                )
                config = await _reserve(db, task)
                if config is None:
                    return

            def eligible(addresses):
                return [address for address in addresses or [] if address not in refused]

            current = await send_email(
                config,
                eligible(task.to_addrs),
                task.subject,
                body_html=task.body_html,
                body_text=task.body_text,
                cc_addrs=eligible(task.cc_addrs) or None,
                bcc_addrs=eligible(task.bcc_addrs) or None,
                reply_to=task.reply_to,
                task_id=task_id,
                before_data=before_data,
                cleanup=cleanup,
                rejections=refused,
            )
            refused.update(current)
        except Exception as exc:
            if claim_id is None:
                raise
            # 异常可能没有消息（如 Fernet InvalidToken），不可用字符串真假表示发送结果。
            if isinstance(exc, SQLAlchemyError):
                error = "数据库操作失败"
            elif isinstance(exc, SMTPRecipientsRefused):
                refused.update(
                    refusal_details({reply.recipient: reply for reply in exc.recipients})
                )
                permanent = any(500 <= reply.code < 600 for reply in exc.recipients)
                error = "全部收件人被拒收"
            elif isinstance(exc, SMTPNotSupported):
                permanent = True
                error = "SMTP 通道不支持此次发送所需的功能，请检查 SMTPUTF8 与认证方式"
            elif isinstance(exc, SMTPConnectTimeoutError):
                error = "SMTP 连接超时"
            elif isinstance(exc, SMTPResponseException) and 400 <= exc.code < 600:
                error = f"SMTP 返回 {exc.code}（{type(exc).__name__}）"
                permanent = 500 <= exc.code < 600
            elif submitting:
                # DATA 阶段没有明确的成功或拒收答复，包含断线和格式异常的响应。
                uncertain = True
                error = f"SMTP 未确认最终结果，投递待核实（{type(exc).__name__}）"
            else:
                error = (str(exc).strip().replace("\x00", "") or type(exc).__name__)[:1000]
            logger.error("发送失败 task=%s, reason=%s", task_id, type(exc).__name__)
        await _finish(task_id, claim_id, project_name, error, refused, uncertain, permanent)
    finally:
        try:
            await cleanup.aclose()
        finally:
            worker_state.active_count -= 1


async def _notify_webhook(
    url: str,
    task_id: str,
    status: str,
    error: str | None = None,
    *,
    event_id: str,
    delivery_round: int,
) -> webhooks.Result:
    payload = {
        "event_id": event_id,
        "task_id": task_id,
        "delivery_round": delivery_round,
        "status": status,
        "error": error,
    }
    try:
        async with asyncio.timeout(10):
            code = await post_webhook(url, payload)
        if 200 <= code < 300:
            return webhooks.Result()
        detail = f"HTTP {code}"
        retry = code in (408, 425, 429) or 500 <= code < 600
    except Exception as exc:
        # 永远不将带凭据或查询参数的地址写入日志或错误列。
        detail = type(exc).__name__
        retry = not isinstance(exc, InvalidDestination)
    logger.warning("回调失败 task=%s event=%s reason=%s", task_id, event_id, detail)
    return webhooks.Result(error=detail, retry=retry)


_dispatcher: webhooks.Dispatcher | None = None


async def _run_claim(task_id, claim_id):
    try:
        await process_task(task_id, claim_id)
    except Exception as exc:
        logger.error("处理任务异常，等待租约恢复 task=%s, reason=%s", task_id, type(exc).__name__)


async def worker_loop() -> None:
    global _dispatcher
    worker_state.running = True
    worker_state.started_at = time.time()
    worker_state.last_poll = None
    active: set[asyncio.Task] = set()
    _dispatcher = webhooks.Dispatcher(_notify_webhook)
    worker_state.callbacks = _dispatcher.health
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
        await _dispatcher.close()
        _dispatcher = None
        worker_state.callbacks = None
