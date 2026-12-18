"""一次连接只投递一封。连接、信封、正文应答和退出有不同的失败语义。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from email.message import EmailMessage

import aiosmtplib
from aiosmtplib.errors import SMTPRecipientRefused, SMTPResponseException, SMTPServerDisconnected

from ..config import settings
from ..core.outbound import smtp_connection_options
from ..models.smtp_config import SmtpConfig

logger = logging.getLogger(__name__)
BeforeData = Callable[[], Awaitable[None]]


class BeforeDataFailure(Exception):
    """连接、认证或信封阶段中断，尚未提交邮件正文。"""


class DeliverySMTP(aiosmtplib.SMTP):
    """沿用库的 SMTPUTF8、收件人处理、换行与点转义，只在 DATA 前校验任务归属。"""

    def __init__(
        self, *, before_data: BeforeData | None, rejections: dict | None = None, **options
    ):
        super().__init__(**options)
        self.before_data = before_data
        self.rejections = rejections
        self.entered_data = False
        self.awaiting_permission = False

    async def rcpt(self, recipient, /, **kwargs):
        try:
            return await super().rcpt(recipient, **kwargs)
        except SMTPRecipientRefused as exc:
            # send_message 在后续命令失败时不返回已收到的逐地址拒收。
            if self.rejections is not None:
                self.rejections[recipient] = refusal_detail(exc)
            raise

    async def data(self, message, /, **kwargs):
        # aiosmtplib 的 DATA 一次完成许可、正文和最终响应。只在本次独占连接的
        # 354 应答处插入租约校验，不改库的命令锁、换行处理、点转义和响应校验。
        protocol = self.protocol
        if protocol is None:
            raise SMTPServerDisconnected("SMTP 已断开")
        self.awaiting_permission = True
        read = protocol.read_response

        async def read_permission(*args, **options):
            response = await read(*args, **options)
            if self.awaiting_permission and response.code == 354:
                self.awaiting_permission = False
                if self.before_data is not None:
                    await self.before_data()
                self.entered_data = True
            return response

        protocol.read_response = read_permission
        try:
            return await super().data(message, **kwargs)
        except BaseException:
            # 已获 354 但资格失效时不能向仍等待正文的对端写 QUIT。
            self.close()
            raise
        finally:
            protocol.read_response = read

    async def rset(self, **kwargs):
        # sendmail 遇到明确拒收时尝试 RSET。此连接不会复用，直接关闭，
        # 避免 RSET 超时掩盖已知的拒收码，或将拒收误记为“结果不明”。
        self.close()
        raise SMTPServerDisconnected("本次投递结束")


def refusal_detail(reply) -> dict:
    return {"code": reply.code, "message": str(reply.message).replace("\x00", "")[:256]}


async def _close(smtp: DeliverySMTP) -> None:
    try:
        if smtp.is_connected:
            async with asyncio.timeout(min(settings.smtp_timeout, 2)):
                await smtp.quit()
    except Exception as exc:
        logger.warning("SMTP 退出失败，保留投递结果 reason=%s", type(exc).__name__)
    finally:
        smtp.close()


async def send(
    message: EmailMessage,
    *,
    config: SmtpConfig,
    password: str,
    recipients: list[str],
    before_data: BeforeData | None,
    cleanup: AsyncExitStack,
    rejections: dict | None = None,
):
    client = None
    stage = "连接"
    try:
        async with asyncio.timeout(settings.smtp_timeout):
            options = await smtp_connection_options(config)
            try:
                client = DeliverySMTP(before_data=before_data, rejections=rejections, **options)
            except Exception:
                if "sock" in options:
                    options["sock"].close()
                raise
            cleanup.push_async_callback(_close, client)
            await client.connect()
            stage = "认证"
            await client.login(config.username, password)
            stage = "信封"
            return await client.send_message(message, recipients=recipients)
    except SMTPResponseException:
        raise
    except (OSError, TimeoutError) as exc:
        if client is not None and client.entered_data:
            raise
        if client is not None and client.awaiting_permission:
            stage = "等待正文许可"
        detail = "超时" if isinstance(exc, TimeoutError) else "中断"
        raise BeforeDataFailure(f"SMTP {stage}{detail}，尚未提交正文") from exc
