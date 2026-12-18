"""离线维护命令。秘密只从服务配置和本机终端读取，不接收命令行明文。"""

import argparse
import asyncio
import sys
from getpass import getpass

from cryptography.fernet import InvalidToken
from sqlalchemy import inspect, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from .config import settings
from .core.security import (
    CryptoService,
    hash_password,
    project_crypto,
    project_digest,
    validate_admin_password,
)
from .db.search_indexes import install_search_indexes
from .db.session import database_timezone
from .models import Admin, Project, SmtpConfig


async def check_credentials(conn: AsyncConnection, key: str, *, old_key: str | None = None) -> int:
    """校验当前密文，或在调用方的同一事务内完成整批换钥。"""
    target = CryptoService(key)
    source = target if old_key is None else CryptoService(old_key)
    if old_key is not None:
        if old_key == key:
            raise ValueError("新旧密钥相同")
        await conn.execute(text("LOCK TABLE smtp_configs IN SHARE ROW EXCLUSIVE MODE"))
    stmt = select(SmtpConfig.id, SmtpConfig.password).order_by(SmtpConfig.id)
    rows = (await conn.execute(stmt)).all()
    for config_id, ciphertext in rows:
        try:
            original = source.decrypt(ciphertext)
        except InvalidToken:
            raise ValueError(f"配置 {config_id} 无法解密，请核对原密钥和备份") from None
        if old_key is not None:
            replacement = target.encrypt(original)
            if target.decrypt(replacement) != original:
                raise ValueError(f"配置 {config_id} 换钥校验失败")
            await conn.execute(
                update(SmtpConfig).where(SmtpConfig.id == config_id).values(password=replacement)
            )
    return len(rows)


async def check_project_keys(conn: AsyncConnection, key: str, *, old_key: str | None = None) -> int:
    """检查可恢复的管理密钥与鉴权摘要，换钥时与 SMTP 密码同事务更新。"""
    columns = await conn.run_sync(
        lambda db: {c["name"] for c in inspect(db).get_columns("projects")}
    )
    if "api_key_encrypted" not in columns:
        # 候选版本在执行迁移前，仍需检查旧表中的 SMTP 密文。
        if "api_key" in columns:
            return 0
        raise ValueError("请先完成数据库升级，再执行换钥")
    if old_key is not None:
        await conn.execute(text("LOCK TABLE projects IN SHARE ROW EXCLUSIVE MODE"))
    target = project_crypto(key)
    source = target if old_key is None else project_crypto(old_key)
    stmt = select(Project.id, Project.api_key_encrypted, Project.api_key_hash)
    rows = (await conn.execute(stmt)).all()
    for project_id, encrypted, digest in rows:
        try:
            original = source.decrypt(encrypted)
        except InvalidToken:
            raise ValueError(f"项目 {project_id} 管理密钥无法解密，请核对原密钥和备份") from None
        if project_digest(original) != digest:
            raise ValueError(f"项目 {project_id} 管理密钥摘要不匹配")
        if old_key is not None:
            replacement = target.encrypt(original)
            if target.decrypt(replacement) != original:
                raise ValueError(f"项目 {project_id} 换钥校验失败")
            await conn.execute(
                update(Project)
                .where(Project.id == project_id)
                .values(api_key_encrypted=replacement)
            )
    return len(rows)


async def reset_admin(conn: AsyncConnection, username: str, password: str) -> None:
    validate_admin_password(password)
    changed = await conn.execute(
        update(Admin)
        .where(Admin.username == username, Admin.is_active.is_(True))
        .values(password_hash=await asyncio.to_thread(hash_password, password))
        .returning(Admin.id)
    )
    if changed.scalar_one_or_none() is None:
        raise ValueError("找不到已启用的管理员")


async def run(action: str, username: str | None = None) -> None:
    settings.validate_startup()
    old_key = None
    if action in ("reset-admin", "rekey") and not sys.stdin.isatty():
        raise ValueError("请在本机交互终端中执行此操作")
    if action == "rekey":
        old_key = getpass("请输入旧 SECRET_KEY（新值从当前服务配置读取） ")
    elif action == "reset-admin":
        password = getpass("新管理员密码 ")
        if password != getpass("再次输入新密码 "):
            raise ValueError("两次输入不一致")

    engine = create_async_engine(settings.database_url, hide_parameters=True)
    try:
        if action == "index-search":
            await install_search_indexes(engine)
            print("已验证主题、收件人搜索索引")
            return
        async with engine.begin() as conn:
            if action == "reset-admin":
                await reset_admin(conn, username, password)
                message = "管理员密码已更新，旧会话已失效"
            else:
                if action == "check":
                    await database_timezone(conn)
                    if await conn.scalar(select(Admin.id).limit(1)) is None:
                        validate_admin_password(settings.admin_default_password)
                count = await check_credentials(conn, settings.secret_key, old_key=old_key)
                projects = await check_project_keys(conn, settings.secret_key, old_key=old_key)
                verb = "已换钥并验证" if action == "rekey" else "已验证"
                message = f"{verb} {count} 条 SMTP 配置和 {projects} 个项目管理密钥"
        print(message)
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("check", help="只读校验启动配置、数据库时区、SMTP 密文和管理密钥")
    commands.add_parser("index-search", help="使用已安装的 pg_trgm 并发建立主题和收件人索引")
    commands.add_parser("rekey", help="停服并备份后将旧 SMTP 密文和管理密钥迁移至当前 SECRET_KEY")
    reset = commands.add_parser("reset-admin", help="重置指定管理员的密码")
    reset.add_argument("username")
    args = parser.parse_args()
    try:
        asyncio.run(run(args.action, getattr(args, "username", None)))
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
