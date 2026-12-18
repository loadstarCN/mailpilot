import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..email_renderer.render import InvalidTemplate, render_message, validate_source
from ..models.email_template import EmailTemplate


async def create_template(
    db: AsyncSession,
    project_id: uuid.UUID,
    *,
    name: str,
    subject: str,
    body_html: str,
    body_text: str | None = None,
    variables: list | None = None,
    description: str | None = None,
    is_active: bool = True,
) -> EmailTemplate:
    template = EmailTemplate(
        project_id=project_id,
        name=name,
        subject=subject,
        body_html=body_html,
        body_text=body_text,
        variables=variables or [],
        description=description,
        is_active=is_active,
    )
    db.add(template)
    await db.commit()
    await db.refresh(template)
    return template


async def list_templates(
    db: AsyncSession, project_id: uuid.UUID | None = None, active_only: bool = False
) -> list[EmailTemplate]:
    stmt = select(EmailTemplate).order_by(EmailTemplate.created_at.desc())
    if project_id:
        stmt = stmt.where(EmailTemplate.project_id == project_id)
    if active_only:
        stmt = stmt.where(EmailTemplate.is_active.is_(True))
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_template(db: AsyncSession, template_id: uuid.UUID) -> EmailTemplate | None:
    return await db.get(EmailTemplate, template_id)


async def template_summaries(db: AsyncSession, project_id, page: int, page_size: int = 20):
    """后台列表只需要摘要。对外 API 继续返回完整内容。"""
    tpl = EmailTemplate
    stmt = select(
        tpl.id,
        tpl.name,
        tpl.project_id,
        tpl.is_active,
        tpl.updated_at,
        func.left(tpl.subject, 90).label("subject"),
        func.left(tpl.description, 100).label("description"),
    )
    count = select(func.count(tpl.id))
    if project_id:
        stmt = stmt.where(tpl.project_id == project_id)
        count = count.where(tpl.project_id == project_id)
    total = await db.scalar(count)
    rows = await db.execute(
        stmt.order_by(tpl.created_at.desc(), tpl.id.desc())
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    return rows.all(), total


async def get_template_by_name(
    db: AsyncSession, project_id: uuid.UUID, name: str, *, active_only: bool = True
) -> EmailTemplate | None:
    stmt = select(EmailTemplate).where(
        EmailTemplate.project_id == project_id,
        EmailTemplate.name == name,
    )
    if active_only:
        stmt = stmt.where(EmailTemplate.is_active.is_(True))
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def update_template(
    db: AsyncSession, template_id: uuid.UUID, **kwargs
) -> EmailTemplate | None:
    template = await db.get(EmailTemplate, template_id)
    if not template:
        return None
    for key, value in kwargs.items():
        if value is not None or key in {"description", "body_text", "variables"}:
            setattr(template, key, value)
    await db.commit()
    await db.refresh(template)
    return template


async def delete_template(db: AsyncSession, template_id: uuid.UUID) -> bool:
    template = await db.get(EmailTemplate, template_id)
    if not template:
        return False
    await db.delete(template)
    await db.commit()
    return True


def render_preview(
    subject_tpl: str, body_html_tpl: str, body_text_tpl: str | None, variables: dict
) -> tuple[str, str, str | None]:
    return render_message(subject_tpl, body_html_tpl, body_text_tpl, variables)


def validate_template_syntax(content: str) -> tuple[bool, str]:
    try:
        validate_source(content, html=True)
        return True, ""
    except InvalidTemplate as exc:
        return False, str(exc)
