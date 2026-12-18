"""与邮件结果同一事务记录回调。HTTP 请求期间不持有数据库连接。"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import session
from ..models.delivery import WebhookEvent
from ..models.email_task import EmailTask
from .state import CallbackHealth

logger = logging.getLogger(__name__)
RETRY_SECONDS = (30, 120, 600, 3600)
LEASE = timedelta(seconds=60)


@dataclass(frozen=True)
class Result:
    error: str | None = None
    retry: bool = False


Notify = Callable[..., Awaitable[Result]]


def enqueue(db: AsyncSession, task) -> uuid.UUID | None:
    if not task.webhook_url or task.status not in ("sent", "failed", "partial", "uncertain"):
        return None
    event_id = uuid.uuid4()
    db.add(
        WebhookEvent(
            id=event_id,
            task_id=task.id,
            delivery_round=task.delivery_round,
            status=task.status,
            error=task.error,
        )
    )
    return event_id


async def _claim(event_id: uuid.UUID | None):
    async with session.async_session_maker() as db:
        stmt = (
            select(WebhookEvent, EmailTask.webhook_url)
            .join(EmailTask, EmailTask.id == WebhookEvent.task_id)
            .where(WebhookEvent.finished_at.is_(None), WebhookEvent.next_attempt_at <= func.now())
            .order_by(WebhookEvent.next_attempt_at, WebhookEvent.id)
            .limit(1)
            .with_for_update(of=WebhookEvent, skip_locked=True)
        )
        if event_id is not None:
            stmt = stmt.where(WebhookEvent.id == event_id)
        record = (await db.execute(stmt)).one_or_none()
        if not record:
            return None
        event, url = record
        if event.attempts >= 1 + len(RETRY_SECONDS):
            # 上一次可能已送达但在落库前退出。租约恢复也须遵守同一尝试上限。
            event.lease_id = None
            event.next_attempt_at = None
            event.finished_at = func.now()
            event.last_error = "最后一次回调结果未写回，请核对接收端记录"
            await db.commit()
            logger.warning("回调租约超时且尝试次数已用尽 event=%s", event.id)
            return None
        event.attempts += 1
        event.lease_id = uuid.uuid4()
        # 若请求已到达对端但本进程退出，租约到期后将重用同一事件编号。
        event.next_attempt_at = func.now() + LEASE
        await db.commit()
        return event, url


async def _record(event: WebhookEvent, outcome: Result):
    retry = outcome.retry and event.attempts <= len(RETRY_SECONDS)
    async with session.async_session_maker() as db:
        result = await db.execute(
            update(WebhookEvent)
            .where(
                WebhookEvent.id == event.id,
                WebhookEvent.lease_id == event.lease_id,
                WebhookEvent.finished_at.is_(None),
            )
            .values(
                last_error=outcome.error,
                lease_id=None,
                next_attempt_at=func.now() + timedelta(seconds=RETRY_SECONDS[event.attempts - 1])
                if retry
                else None,
                finished_at=None if retry else func.now(),
            )
        )
        await db.commit()
        if not result.rowcount:
            logger.warning("回调租约已过期，跳过回写 event=%s", event.id)
        elif outcome.error and not retry:
            logger.warning(
                "回调已终止 event=%s task=%s attempts=%s", event.id, event.task_id, event.attempts
            )


async def dispatch_one(notify: Notify, event_id: uuid.UUID | None = None) -> bool:
    claimed = await _claim(event_id)
    if not claimed:
        return False
    event, url = claimed
    result = await notify(
        url,
        str(event.task_id),
        event.status,
        event.error,
        event_id=str(event.id),
        delivery_round=event.delivery_round,
    )
    await _record(event, result)
    return True


class Dispatcher:
    """唤醒信号只用于减少等待。数据库是唯一队列，重启时也会扫描。"""

    def __init__(self, notify: Notify):
        self.notify = notify
        self.health = CallbackHealth()
        self.stopping = False
        self.wake = asyncio.Event()
        self.workers = [asyncio.create_task(self._run()) for _ in range(2)]

    async def _run(self):
        while True:
            self.wake.clear()
            try:
                sent = await dispatch_one(self.notify)
                self.health.success()
                if sent:
                    continue
            except Exception as exc:
                self.health.errors += 1
                logger.error("回调处理异常，等待恢复 reason=%s", type(exc).__name__)
            if self.stopping:
                return
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=2)
            except TimeoutError:
                pass

    async def close(self):
        self.stopping = True
        self.wake.set()
        _, pending = await asyncio.wait(self.workers, timeout=10)
        if pending:
            logger.warning("停机时仍有回调待处理，下次启动将继续")
            for job in pending:
                job.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
