from contextlib import AsyncExitStack
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from ..models.smtp_config import SmtpConfig
from ..services.smtp_service import decrypt_password
from . import smtp_transport


def message_id(task_id, from_email: str) -> str:
    domain = from_email.rpartition("@")[2].encode("idna").decode("ascii")
    return f"<{task_id}@{domain}>" if task_id else make_msgid(domain=domain)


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
    before_data: smtp_transport.BeforeData | None = None,
    cleanup: AsyncExitStack | None = None,
    rejections: dict | None = None,
) -> dict:
    msg = EmailMessage()
    username, domain = smtp_config.from_email.rsplit("@", 1)
    msg["From"] = Address(
        display_name=smtp_config.from_name or "",
        username=username,
        domain=domain,
    )
    msg["To"] = ", ".join(to_addrs) if to_addrs else "undisclosed-recipients:;"
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = message_id(task_id, smtp_config.from_email)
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
    async with AsyncExitStack() as local:
        refused, _ = await smtp_transport.send(
            msg,
            config=smtp_config,
            password=password,
            recipients=recipients,
            before_data=before_data,
            cleanup=cleanup if cleanup is not None else local,
            rejections=rejections,
        )
        return refusal_details(refused)


def refusal_details(refused: dict) -> dict:
    return {address: smtp_transport.refusal_detail(reply) for address, reply in refused.items()}
