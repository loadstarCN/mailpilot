import secrets

import pytest
from sqlalchemy import select, text, update

from app.config import settings
from app.core.security import CryptoService, hash_password, project_crypto
from app.db.session import database_timezone
from app.maintenance import check_credentials, check_project_keys, reset_admin
from app.models import Admin, Project, SmtpConfig
from app.services import admin_service


async def test_preflight_requires_recognizable_database_timezone(database):
    async with database.kw["bind"].begin() as conn:
        await conn.execute(text("SET LOCAL TIME ZONE 'Asia/Shanghai'"))
        assert (await database_timezone(conn)).key == "Asia/Shanghai"
        await conn.execute(text("SET LOCAL TIME ZONE INTERVAL '+08:00' HOUR TO MINUTE"))
        with pytest.raises(RuntimeError, match="IANA"):
            await database_timezone(conn)


async def test_atomic_rekey_and_read_only_check(database, configure):
    await configure(password="first")
    await configure(password="second", is_default=False)
    engine = database.kw["bind"]
    new_key = secrets.token_hex(32)
    query = select(SmtpConfig.password).order_by(SmtpConfig.id)
    async with engine.begin() as conn:
        originals = (await conn.scalars(query)).all()
        assert await check_credentials(conn, settings.secret_key) == 2
        assert (await conn.scalars(query)).all() == originals
    async with engine.begin() as conn:
        assert await check_credentials(conn, new_key, old_key=settings.secret_key) == 2
    async with engine.begin() as conn:
        assert await check_credentials(conn, new_key) == 2
        after = (await conn.scalars(query)).all()
        assert not set(originals).intersection(after)
        assert {CryptoService(new_key).decrypt(item) for item in after} == {"first", "second"}


async def test_rekey_failure_rolls_back_previous_updates(database, configure):
    await configure()
    await configure(is_default=False)
    engine = database.kw["bind"]
    query = select(SmtpConfig.password).order_by(SmtpConfig.id)
    async with engine.begin() as conn:
        last = await conn.scalar(select(SmtpConfig.id).order_by(SmtpConfig.id.desc()).limit(1))
        await conn.execute(
            update(SmtpConfig).where(SmtpConfig.id == last).values(password="invalid")
        )
        original = (await conn.scalars(query)).all()
    with pytest.raises(ValueError, match="无法解密"):
        async with engine.begin() as conn:
            await check_credentials(conn, secrets.token_hex(32), old_key=settings.secret_key)
    async with engine.begin() as conn:
        assert (await conn.scalars(query)).all() == original


async def test_admin_bootstrap_and_legacy_reset(database):
    async with database() as db:
        with pytest.raises(ValueError):
            await admin_service.ensure_default_admin(db, "admin", "")
        db.add(Admin(username="admin", password_hash=hash_password("changeme")))
        await db.commit()
        assert await admin_service.authenticate(db, "admin", "changeme") is None
    async with database.kw["bind"].begin() as conn:
        with pytest.raises(ValueError):
            await reset_admin(conn, "admin", "short")
        await reset_admin(conn, "admin", "safe-temporary-password")
    async with database() as db:
        assert await admin_service.authenticate(db, "admin", "safe-temporary-password")
        await admin_service.ensure_default_admin(db, "admin", "")


async def test_rekey_project_and_smtp_are_atomic(database, project, configure):
    await configure()
    engine = database.kw["bind"]
    new_key = secrets.token_hex(32)
    query = select(Project.api_key_encrypted, Project.api_key_hash)
    async with engine.begin() as conn:
        original = (await conn.execute(query)).one()
        assert project.api_key not in original
        assert await check_project_keys(conn, settings.secret_key) == 1
        previous = await conn.scalar(select(SmtpConfig.password))
    with pytest.raises(ValueError, match="摘要不匹配"):
        async with engine.begin() as conn:
            await check_credentials(conn, new_key, old_key=settings.secret_key)
            await conn.execute(update(Project).values(api_key_hash="invalid"))
            await check_project_keys(conn, new_key, old_key=settings.secret_key)
    async with engine.begin() as conn:
        assert previous == await conn.scalar(select(SmtpConfig.password))
        assert original == (await conn.execute(query)).one()
        assert await check_credentials(conn, new_key, old_key=settings.secret_key) == 1
        assert await check_project_keys(conn, new_key, old_key=settings.secret_key) == 1
    async with engine.begin() as conn:
        assert await check_project_keys(conn, new_key) == 1
        encrypted, digest = (await conn.execute(query)).one()
        assert digest == project.api_key_hash and encrypted != project.api_key_encrypted
        assert project_crypto(new_key).decrypt(encrypted) == project.api_key
