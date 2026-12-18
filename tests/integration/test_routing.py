"""重试时的通道选择、轮次和在途保护。"""

import asyncio

import aiosmtplib
import pytest

from app.models import EmailTask
from app.services import smtp_service
from app.worker import loop, smtp_transport


async def deliver(claim):
    job = await claim()
    assert job
    await loop.process_task(job.id, job.claim_id)


@pytest.mark.parametrize("requested", [False, True])
@pytest.mark.parametrize("retire", ["keep", "disable", "delete"])
async def test_retry_route_is_bound_per_round(
    requested, retire, database, configure, enqueue, claim, smtp_mock, client
):
    original = await configure(name="A")
    task = await enqueue(smtp_config_id=original.id if requested else None, max_retries=1)
    smtp_mock.side_effect = aiosmtplib.errors.SMTPDataError(451, "later")
    await deliver(claim)
    other = await configure(name="B")
    async with database() as db:
        if retire == "delete":
            assert await smtp_service.delete_smtp_config(db, original.id)
        elif retire == "disable":
            await smtp_service.update_smtp_config(db, original.id, is_active=False)
        row = await db.get(EmailTask, task.id)
        assert row.status == "retry" and row.bound_smtp_id == original.id
        row.next_retry_at = None
        await db.commit()

    await deliver(claim)
    assert [c.kwargs["config"].id for c in smtp_mock.await_args_list] == [original.id] * (
        2 if retire == "keep" else 1
    )
    async with database() as db:
        assert (await db.get(EmailTask, task.id)).status == "failed"

    smtp_mock.side_effect = None
    smtp_mock.reset_mock()
    assert (await client.post(f"/api/v1/tasks/{task.id}/retry")).status_code == 200
    await deliver(claim)
    async with database() as db:
        row = await db.get(EmailTask, task.id)
        assert row.delivery_round == 2
        if requested and retire != "keep":
            assert row.status == "retry" and row.requested_smtp_id == original.id
            smtp_mock.assert_not_awaited()
        else:
            assert row.status == "sent"
            assert row.bound_smtp_id == (original.id if requested else other.id)
            assert smtp_mock.await_args.kwargs["config"].id == row.bound_smtp_id


async def test_cannot_delete_between_reservation_and_data(
    database, configure, enqueue, claim, smtp_mock, monkeypatch
):
    config = await configure()
    task = await enqueue()
    reserved, resume = asyncio.Event(), asyncio.Event()
    transport = smtp_transport.send

    async def pause(*args, **kwargs):
        reserved.set()
        await resume.wait()
        return await transport(*args, **kwargs)

    monkeypatch.setattr(smtp_transport, "send", pause)
    sending = asyncio.create_task(deliver(claim))
    try:
        await asyncio.wait_for(reserved.wait(), timeout=5)
        async with database() as db:
            assert not await asyncio.wait_for(smtp_service.delete_smtp_config(db, config.id), 3)
            before = await db.get(EmailTask, task.id)
            assert before.reserved_at and before.delivery_started_at is None
    finally:
        resume.set()
        await asyncio.wait_for(sending, 5)
    smtp_mock.assert_awaited_once()
    async with database() as db:
        assert (await db.get(EmailTask, task.id)).status == "sent"
        assert await smtp_service.delete_smtp_config(db, config.id)


async def test_old_retry_cannot_reopen_next_failed_round(
    client, database, configure, enqueue, claim, smtp_mock
):
    await configure()
    task = await enqueue(max_retries=0)
    smtp_mock.side_effect = aiosmtplib.errors.SMTPDataError(554, "refused")
    url = f"/api/v1/tasks/{task.id}/retry"
    await deliver(claim)
    assert (await client.post(url)).status_code == 200
    await deliver(claim)
    for suffix in ("", "?expected_round=1"):
        assert (await client.post(url + suffix)).status_code == 409
    async with database() as db:
        row = await db.get(EmailTask, task.id)
        assert row.delivery_round == 2 and row.status == "failed"
    assert (await client.post(url + "?expected_round=2")).status_code == 200
    assert (await client.post(url + "?expected_round=0")).status_code == 422


async def test_api_config_revision_guards_a_changed_default(client, configure):
    original = await configure(name="original")
    path = f"/api/v1/config/smtp/{original.id}"
    revision = (await client.get("/api/v1/config/smtp")).json()[0]["revision"]
    assert revision == original.revision
    await configure(name="replacement")
    conflict = await client.put(
        path + f"?expected_revision={revision}", json={"name": "rename", "is_default": True}
    )
    assert conflict.status_code == 409
    rows = (await client.get("/api/v1/config/smtp")).json()
    assert [item["name"] for item in rows if item["is_default"]] == ["replacement"]
    latest = next(item for item in rows if item["id"] == str(original.id))
    assert latest["revision"] > revision and latest["name"] == "original"
    response = await client.put(
        path + f"?expected_revision={latest['revision']}", json={"name": "new"}
    )
    assert response.status_code == 200 and response.json()["revision"] == latest["revision"] + 1
    assert not response.json()["is_default"] and "password" not in response.json()
    assert (await client.put(path, json={"name": "legacy"})).status_code == 200
