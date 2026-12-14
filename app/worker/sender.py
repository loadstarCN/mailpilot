import asyncio
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

import aiosmtplib
from aiosmtplib.errors import SMTPConnectTimeoutError

from ..config import settings
from ..core.outbound import smtp_connection_options
from ..models.smtp_config import SmtpConfig
from ..services.smtp_service import decrypt_password


async def send_email(
    smtp_config: SmtpConfig,
    to_addrs: list[str],
    subject: str,
    body_html: str | None = None,
    body_text: str | None = None,
    cc_addrs: list[str] | None = None,
    bcc_addrs: list[str] | None = None,
    reply_to: str | None = None,
    task_id=None,
) -> dict:
    msg = EmailMessage()
    msg["From"] = formataddr((smtp_config.from_name or "", smtp_config.from_email))
    msg["To"] = ", ".join(to_addrs) if to_addrs else "undisclosed-recipients:;"
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    domain = smtp_config.from_email.rpartition("@")[2]
    msg["Message-ID"] = f"<{task_id}@{domain}>" if task_id else make_msgid(domain=domain)
    if cc_addrs:
        msg["Cc"] = ", ".join(cc_addrs)
    if reply_to:
        msg["Reply-To"] = reply_to
    if body_text:
        msg.set_content(body_text)
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    if not body_html and not body_text:
        raise ValueError("邮件正文为空")

    recipients = list(dict.fromkeys([*to_addrs, *(cc_addrs or ()), *(bcc_addrs or ())]))
    password = decrypt_password(smtp_config.password)
    connecting = True
    try:
        async with asyncio.timeout(settings.smtp_timeout):
            options = await smtp_connection_options(smtp_config)
            connecting = False
            refused, _ = await aiosmtplib.send(
                msg,
                **options,
                username=smtp_config.username,
                password=password,
                recipients=recipients,
            )
    except TimeoutError as exc:
        if connecting:
            raise SMTPConnectTimeoutError("SMTP 连接超时") from exc
        raise
    return refusal_details(refused)


def refusal_details(refused: dict) -> dict:
    return {
        address: {"code": reply.code, "message": str(reply.message).replace("\x00", "")[:256]}
        for address, reply in refused.items()
    }
