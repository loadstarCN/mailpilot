import secrets
import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ..core.auth import SEND_PREFIX, sender_digest
from ..models.delivery import WebhookEvent
from ..models.email_task import EmailTask
from ..models.project import Project
from ..models.smtp_config import SmtpConfig


async def create_project(db: AsyncSession, name: str) -> Project:
    project = Project(
        name=name,
        api_key=secrets.token_hex(32),
    )
    db.add(project)
    await db.commit()
    await db.refresh(project)
    return project


async def list_projects(db: AsyncSession) -> list[Project]:
    result = await db.execute(
        select(Project)
        .options(load_only(Project.id, Project.name, Project.is_active))
        .order_by(Project.created_at.desc(), Project.id)
    )
    return list(result.scalars().all())


async def project_summaries(db: AsyncSession):
    """只读管理列表不取密文，短标识取自摘要。"""
    counts = (
        select(
            EmailTask.project_id,
            func.count().filter(EmailTask.status.in_(["pending", "retry"])).label("queued"),
            func.count().filter(EmailTask.status == "processing").label("processing"),
            func.count().filter(EmailTask.status == "uncertain").label("uncertain"),
        )
        .where(EmailTask.status.in_(["pending", "retry", "processing", "uncertain"]))
        .group_by(EmailTask.project_id)
        .subquery()
    )
    callbacks = (
        select(EmailTask.project_id, func.count().label("pending"))
        .join(WebhookEvent, WebhookEvent.task_id == EmailTask.id)
        .where(WebhookEvent.finished_at.is_(None))
        .group_by(EmailTask.project_id)
        .subquery()
    )
    default = (
        select(SmtpConfig.id)
        .where(
            SmtpConfig.project_id == Project.id,
            SmtpConfig.is_default.is_(True),
            SmtpConfig.is_active.is_(True),
        )
        .exists()
    )
    return (
        await db.execute(
            select(
                Project.id,
                Project.name,
                Project.is_active,
                Project.created_at,
                Project.updated_at,
                func.left(Project.api_key_hash, 8).label("fingerprint"),
                Project.sender_key_hash.is_not(None).label("has_sender"),
                default.label("has_default"),
                func.coalesce(callbacks.c.pending, 0).label("callbacks"),
                func.coalesce(counts.c.queued, 0).label("queued"),
                func.coalesce(counts.c.processing, 0).label("processing"),
                func.coalesce(counts.c.uncertain, 0).label("uncertain"),
            )
            .outerjoin(counts, counts.c.project_id == Project.id)
            .outerjoin(callbacks, callbacks.c.project_id == Project.id)
            .order_by(Project.created_at.desc(), Project.id)
        )
    ).all()


async def get_project(db: AsyncSession, project_id: uuid.UUID) -> Project | None:
    return await db.get(Project, project_id)


async def update_project(
    db: AsyncSession,
    project_id: uuid.UUID,
    *,
    name: str | None = None,
    is_active: bool | None = None,
) -> Project | None:
    project = await db.get(Project, project_id)
    if not project:
        return None
    if name is not None:
        project.name = name
    if is_active is not None:
        project.is_active = is_active
    await db.commit()
    await db.refresh(project)
    return project


async def regenerate_api_key(db: AsyncSession, project_id: uuid.UUID) -> Project | None:
    project = await db.get(Project, project_id)
    if not project:
        return None
    project.api_key = secrets.token_hex(32)
    await db.commit()
    await db.refresh(project)
    return project


async def delete_project(db: AsyncSession, project_id: uuid.UUID) -> bool:
    # 与领取时的项目共享锁互斥，避免检查通过后又有任务进入 processing。
    project = await db.get(Project, project_id, with_for_update=True)
    if not project:
        return False
    sending = await db.scalar(
        select(EmailTask.id)
        .where(EmailTask.project_id == project_id, EmailTask.status == "processing")
        .limit(1)
    )
    pending = await db.scalar(
        select(WebhookEvent.id)
        .join(EmailTask, WebhookEvent.task_id == EmailTask.id)
        .where(EmailTask.project_id == project_id, WebhookEvent.finished_at.is_(None))
        .limit(1)
    )
    if sending is not None or pending is not None:
        await db.rollback()
        return False
    await db.delete(project)
    await db.commit()
    return True


class SenderKeyConflict(Exception):
    """签发、轮换或撤销时原密钥状态已变化。"""


async def change_sender_key(
    db: AsyncSession, project: Project, *, revoke: bool, replace: bool = False
) -> str | None:
    """首次签发不能覆盖现值。轮换与撤销仅操作提交者已确认的那一把密钥。"""
    expected = project.sender_key_hash if replace or revoke else None
    if (replace or revoke) and not expected:
        raise SenderKeyConflict
    key = None if revoke else SEND_PREFIX + secrets.token_urlsafe(32)
    changed = await db.scalar(
        update(Project)
        .where(Project.id == project.id, Project.sender_key_hash == expected)
        .values(sender_key_hash=sender_digest(key) if key else None)
        .returning(Project.id)
    )
    if not changed:
        raise SenderKeyConflict
    await db.commit()
    return key
