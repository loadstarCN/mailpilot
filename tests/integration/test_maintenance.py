import secrets

import pytest
from sqlalchemy import select, update

from app.config import settings
from app.core.security import CryptoService, hash_password
from app.maintenance import check_credentials, reset_admin
from app.models import Admin, SmtpConfig
from app.services import admin_service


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
