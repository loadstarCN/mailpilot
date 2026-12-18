import hashlib

from fastapi import Depends, HTTPException, Security
from fastapi.security import APIKeyHeader
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from ..db.session import get_db
from ..models.project import Project
from .security import project_digest

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
SEND_PREFIX = "mp_send_"


def sender_digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def get_current_project(
    api_key: str | None = Security(api_key_header),
    db: AsyncSession = Depends(get_db),
) -> Project:
    if not api_key:
        raise HTTPException(status_code=401, detail="Missing API key")
    match = (
        Project.sender_key_hash == sender_digest(api_key)
        if api_key.startswith(SEND_PREFIX)
        else Project.api_key_hash == project_digest(api_key)
    )
    project = (
        await db.execute(
            select(Project)
            .options(defer(Project.api_key_encrypted))
            .where(match, Project.is_active.is_(True))
        )
    ).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=401, detail="Invalid API key")
    return project


async def require_management(
    project: Project = Depends(get_current_project),
    api_key: str | None = Security(api_key_header),
) -> Project:
    if api_key and api_key.startswith(SEND_PREFIX):
        raise HTTPException(status_code=403, detail="发信密钥无配置管理权限")
    return project
