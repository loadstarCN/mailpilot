"""跨请求、跨进程的入队去重。键和任务共享同一提交边界。"""

import hashlib
import json
import uuid
from datetime import timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.delivery import SubmissionKey
from ..models.email_task import EmailTask
from ..schemas.send import SendRequest, SendTemplateRequest


class KeyConflict(Exception):
    pass


def request_hash(request: SendRequest | SendTemplateRequest) -> str:
    # 对验证后的字段计算摘要，忽略 JSON 对象键顺序及等价的默认值。
    values = request.model_dump(mode="json")
    if request.scheduled_at:
        values["scheduled_at"] = request.scheduled_at.astimezone(timezone.utc).isoformat()
    kind = "template" if isinstance(request, SendTemplateRequest) else "direct"
    canonical = json.dumps(
        [kind, values], sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


async def reserve(
    db: AsyncSession,
    project_id: uuid.UUID,
    key: str,
    request: SendRequest | SendTemplateRequest,
) -> tuple[uuid.UUID, str | None]:
    """返回预分配编号。已有同内容任务则同时返回其当前状态。"""
    key_hash = hashlib.sha256(key.encode()).hexdigest()
    digest = request_hash(request)
    task_id = uuid.uuid4()
    stmt = (
        insert(SubmissionKey)
        .values(key_hash=key_hash, project_id=project_id, task_id=task_id, request_hash=digest)
        .on_conflict_do_nothing(index_elements=["project_id", "key_hash"])
        .returning(SubmissionKey.task_id)
    )
    if await db.scalar(stmt) is not None:
        # 延迟外键允许本事务随后创建任务。解析失败时整个事务回滚，键可再次使用。
        return task_id, None

    # READ COMMITTED 下，INSERT 等到并发请求提交或回滚后才返回。
    existing = (
        await db.execute(
            select(SubmissionKey.task_id, SubmissionKey.request_hash, EmailTask.status)
            .join(EmailTask, SubmissionKey.task_id == EmailTask.id)
            .where(
                SubmissionKey.project_id == project_id,
                SubmissionKey.key_hash == key_hash,
                EmailTask.project_id == project_id,
            )
        )
    ).one_or_none()
    if not existing or existing.request_hash != digest:
        raise KeyConflict
    return existing.task_id, existing.status
