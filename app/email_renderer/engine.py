import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.email_template import EmailTemplate
from .render import render_message


class TemplateNotFound(Exception):
    pass


async def render_email_template(
    db: AsyncSession,
    project_id: uuid.UUID,
    template_name: str,
    variables: dict,
    *,
    created_at: datetime | None = None,
) -> tuple[str, str, str | None]:
    """渲染邮件模板，返回 (subject, body_html, body_text)"""
    result = await db.execute(
        select(EmailTemplate).where(
            EmailTemplate.project_id == project_id,
            EmailTemplate.name == template_name,
            EmailTemplate.is_active.is_(True),
        )
    )
    template = result.scalar_one_or_none()
    if not template or (created_at and template.created_at > created_at):
        raise TemplateNotFound(f"模板 '{template_name}' 不存在")

    return render_message(template.subject, template.body_html, template.body_text, variables)
