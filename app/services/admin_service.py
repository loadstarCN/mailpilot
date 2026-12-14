import asyncio
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.security import hash_password, validate_admin_password, verify_password
from ..models.admin import Admin


async def authenticate(db: AsyncSession, username: str, password: str) -> Admin | None:
    # 老版本可能已经用公开的初始密码创建了账号。通过本机维护命令重置。
    if password == "changeme" or not username or len(username) > 50 or "\x00" in username:
        return None
    result = await db.execute(
        select(Admin).where(
            Admin.username == username,
            Admin.is_active.is_(True),
        )
    )
    admin = result.scalar_one_or_none()
    if not admin or not await asyncio.to_thread(verify_password, password, admin.password_hash):
        return None
    admin.last_login_at = datetime.now(timezone.utc)
    await db.commit()
    return admin


async def ensure_default_admin(db: AsyncSession, username: str, password: str) -> None:
    result = await db.execute(select(func.count(Admin.id)))
    count = result.scalar() or 0
    if count == 0:
        validate_admin_password(password)
        admin = Admin(
            username=username,
            password_hash=await asyncio.to_thread(hash_password, password),
        )
        db.add(admin)
        await db.commit()


async def change_password(
    db: AsyncSession, admin_id: uuid.UUID, old_password: str, new_password: str
) -> tuple[bool, str]:
    try:
        validate_admin_password(new_password)
    except ValueError as exc:
        return False, str(exc)
    admin = await db.get(Admin, admin_id, with_for_update=True, populate_existing=True)
    if not admin:
        return False, "管理员不存在"
    if not await asyncio.to_thread(verify_password, old_password, admin.password_hash):
        return False, "原密码错误"
    admin.password_hash = await asyncio.to_thread(hash_password, new_password)
    await db.commit()
    return True, "密码已修改"
