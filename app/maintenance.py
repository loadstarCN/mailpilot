"""离线维护命令。秘密只从服务配置和本机终端读取，不接收命令行明文。"""

import argparse
import asyncio
import sys
from getpass import getpass

from cryptography.fernet import InvalidToken
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from .config import settings
from .core.security import CryptoService, hash_password, validate_admin_password
from .models import Admin, SmtpConfig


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
    if action != "check" and not sys.stdin.isatty():
        raise ValueError("请在本机交互终端中执行此操作")
    if action == "rekey":
        old_key = getpass("请输入旧 SECRET_KEY（新值从当前服务配置读取） ")
    elif action == "reset-admin":
        password = getpass("新管理员密码 ")
        if password != getpass("再次输入新密码 "):
            raise ValueError("两次输入不一致")

    engine = create_async_engine(settings.database_url, hide_parameters=True)
    try:
        async with engine.begin() as conn:
            if action == "reset-admin":
                await reset_admin(conn, username, password)
                message = "管理员密码已更新，旧会话已失效"
            else:
                if action == "check" and await conn.scalar(select(Admin.id).limit(1)) is None:
                    validate_admin_password(settings.admin_default_password)
                count = await check_credentials(conn, settings.secret_key, old_key=old_key)
                verb = "已换钥并验证" if action == "rekey" else "已验证"
                message = f"{verb} {count} 条 SMTP 配置"
        print(message)
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("check", help="只读校验启动配置和 SMTP 密文")
    commands.add_parser("rekey", help="停服并备份后将旧 SMTP 密文迁移至当前 SECRET_KEY")
    reset = commands.add_parser("reset-admin", help="重置指定管理员的密码")
    reset.add_argument("username")
    args = parser.parse_args()
    try:
        asyncio.run(run(args.action, getattr(args, "username", None)))
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
