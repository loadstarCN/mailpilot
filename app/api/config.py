import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.auth import require_management
from ..models.project import Project
from ..schemas.smtp_config import (
    SmtpConfigCreate,
    SmtpConfigResponse,
    SmtpConfigUpdate,
    SmtpTestResponse,
)
from ..services import smtp_service
from .deps import get_db

router = APIRouter(prefix="/config/smtp", tags=["config"])


@router.get("", response_model=list[SmtpConfigResponse])
async def list_smtp_configs(
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(require_management),
):
    return await smtp_service.list_smtp_configs(db, project.id)


@router.post("", response_model=SmtpConfigResponse, status_code=201)
async def create_smtp_config(
    req: SmtpConfigCreate,
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(require_management),
):
    return await smtp_service.create_smtp_config(db, project.id, **req.model_dump())


@router.put("/{config_id}", response_model=SmtpConfigResponse)
async def update_smtp_config(
    config_id: uuid.UUID,
    req: SmtpConfigUpdate,
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(require_management),
):
    existing = await smtp_service.get_smtp_config(db, config_id)
    if not existing or existing.project_id != project.id:
        raise HTTPException(status_code=404, detail="配置不存在")
    updated = await smtp_service.update_smtp_config(db, config_id, **req.changes())
    if updated is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    return updated


@router.post("/{config_id}/test", response_model=SmtpTestResponse)
async def test_smtp_config(
    config_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(require_management),
):
    existing = await smtp_service.get_smtp_config(db, config_id)
    if not existing or existing.project_id != project.id:
        raise HTTPException(status_code=404, detail="配置不存在")
    success, message = await smtp_service.test_connection(db, config_id)
    return SmtpTestResponse(success=success, message=message)
