import asyncio
from datetime import datetime, timedelta, timezone

import aiosmtplib
import pytest
from aiosmtplib.response import SMTPResponse
from sqlalchemy import select, update

from app.config import settings
from app.models import EmailTask, SmtpConfig
from app.services import project_service, smtp_service, task_service
from app.worker import loop as worker
from app.worker.state import worker_state


@pytest.mark.parametrize("window", ["hour", "day"])
async def test_parallel_quota_reservations(smtp_mock, database, configure, enqueue, claim, window):
    await configure(**{f"max_per_{window}": 1})
    for _ in range(4):
        await enqueue()
    jobs = await asyncio.gather(*(claim() for _ in range(4)))
    assert len({t.id for t in jobs}) == 4
    sending = asyncio.Event()
    release = asyncio.Event()

    async def send(*args, **kwargs):
        assert database.kw["bind"].pool.checkedout() == 0
        sending.set()
        await release.wait()
        return {}, "queued"

    smtp_mock.side_effect = send
    first = asyncio.create_task(worker.process_task(jobs[0].id, jobs[0].claim_id))
    try:
        await asyncio.wait_for(sending.wait(), 5)
        await asyncio.wait_for(
            asyncio.gather(*(worker.process_task(t.id, t.claim_id) for t in jobs[1:])), 5
        )
    finally:
        release.set()
        await first
    assert smtp_mock.await_count == 1
    async with database() as db:
        items = (await db.scalars(select(EmailTask))).all()
    assert sum(t.status == "sent" for t in items) == 1
    assert (
        sum(
            t.status == "retry" and t.retry_count == 0 and t.next_retry_at is not None
            for t in items
        )
        == 3
    )


async def test_stale_worker_cannot_send_or_rewrite(
    smtp_mock, database, configure, enqueue, claim, project
):
    await configure()
    job = await enqueue()
    first = await claim()
    async with database() as db:
        ok, _ = await task_service.cancel_task(db, job.id, project.id)
        assert not ok
        record = await db.get(EmailTask, job.id)
        record.processing_at = datetime.now(timezone.utc) - timedelta(hours=1)
        await db.commit()
        await worker.recover_stale_tasks(db)
    second = await claim()
    assert first.id == second.id and first.claim_id != second.claim_id
    await worker.process_task(first.id, first.claim_id)
    assert not smtp_mock.called
    await worker.process_task(second.id, second.claim_id)
    assert smtp_mock.await_count == 1
    async with database() as db:
        assert (await db.get(EmailTask, job.id)).status == "sent"


async def test_interrupted_delivery_is_not_resent(smtp_mock, database, configure, enqueue, claim):
    await configure()
    await enqueue()
    first = await claim()
    async with database() as db:
        record = await db.get(EmailTask, first.id)
        record.processing_at = record.delivery_started_at = datetime.now(timezone.utc) - timedelta(
            hours=1
        )
        await db.commit()
        await worker.recover_stale_tasks(db)
    assert await claim() is None
    await worker.process_task(first.id, first.claim_id)
    assert not smtp_mock.called
    async with database() as db:
        assert (await db.get(EmailTask, first.id)).status == "uncertain"
        assert not (await task_service.retry_task(db, first.id))[0]


async def test_disabled_project_and_cancelled_job(
    smtp_mock, database, configure, enqueue, claim, project
):
    await configure()
    job = await enqueue()
    async with database() as db:
        await project_service.update_project(db, project.id, is_active=False)
        assert await claim() is None
        await project_service.update_project(db, project.id, is_active=True)
        assert (await task_service.cancel_task(db, job.id, project.id))[0]
    assert await claim() is None
    await worker.process_task(job.id)
    assert not smtp_mock.called


@pytest.mark.parametrize("delete", [False, True])
async def test_invalid_explicit_route_never_falls_back(
    smtp_mock, database, configure, enqueue, claim, delete
):
    await configure()
    old = await configure(is_default=False)
    await enqueue(smtp_config_id=old.id, max_retries=0)
    async with database() as db:
        if delete:
            await smtp_service.delete_smtp_config(db, old.id)
        else:
            await smtp_service.update_smtp_config(db, old.id, is_active=False)
    first = await claim()
    await worker.process_task(first.id)
    assert not smtp_mock.called
    async with database() as db:
        assert (await db.get(EmailTask, first.id)).status == "failed"


async def test_decryption_failure_does_not_report_success(
    smtp_mock, database, configure, enqueue, claim
):
    smtp = await configure()
    async with database() as db:
        await db.execute(
            update(SmtpConfig).where(SmtpConfig.id == smtp.id).values(password="invalid")
        )
        await db.commit()
    await enqueue(max_retries=0, webhook_url="https://example.invalid/notify")
    job = await claim()
    await worker.process_task(job.id)
    assert not smtp_mock.called
    async with database() as db:
        result = await db.get(EmailTask, job.id)
        assert result.status == "failed" and result.error and not result.sent_at
    assert worker.post_webhook.await_args.args[1]["status"] == "failed"


async def test_partial_refusal_is_accounted_and_visible(
    smtp_mock, database, configure, enqueue, claim, client
):
    await configure(max_per_day=1)
    await enqueue(
        to_addrs=["a@example.com", "b@example.com"], webhook_url="https://example.invalid"
    )
    smtp_mock.return_value = ({"b@example.com": SMTPResponse(550, "unknown")}, "ok")
    job = await claim()
    await worker.process_task(job.id)
    item = (await client.get(f"/api/v1/tasks/{job.id}")).json()
    assert item["status"] == "partial"
    assert item["rejected_recipients"]["b@example.com"]["code"] == 550
    assert worker.post_webhook.await_args.args[1]["status"] == "partial"
    assert (await client.post(f"/api/v1/tasks/{job.id}/retry")).status_code == 400
    await enqueue()
    await worker.process_task((await claim()).id)
    assert smtp_mock.await_count == 1


async def test_worker_limit_and_callback_drain(smtp_mock, configure, enqueue, monkeypatch):
    await configure()
    for _ in range(3):
        await enqueue(webhook_url="https://example.invalid/notify")
    monkeypatch.setattr(settings, "worker_concurrency", 1)
    monkeypatch.setattr(settings, "worker_poll_interval", 0.01)
    delivered = asyncio.Event()
    unblock = asyncio.Event()
    active = peak = 0

    async def slow_smtp(*args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.08)
        active -= 1
        if smtp_mock.await_count == 3:
            delivered.set()
        return {}, "queued"

    async def blocked_webhook(*args, **kwargs):
        await unblock.wait()
        return 204

    smtp_mock.side_effect = slow_smtp
    worker.post_webhook.side_effect = blocked_webhook
    polling = asyncio.create_task(worker.worker_loop())
    try:
        await asyncio.wait_for(delivered.wait(), 5)
    finally:
        worker_state.running = False
        unblock.set()
        await asyncio.wait_for(polling, 5)
    assert peak == 1 and worker_state.active_count == 0
    assert worker.post_webhook.await_count == 3


async def test_retry_temporary_recipient_once_without_exposing_bcc(
    smtp_mock,
    database,
    configure,
    enqueue,
    claim,
    client,
):
    smtp = await configure()
    await enqueue(
        to_addrs=["ok@example.com"],
        cc_addrs=["gone@example.com"],
        bcc_addrs=["later@example.com"],
        subject="original",
        body_text="original body",
    )
    smtp_mock.return_value = (
        {
            "gone@example.com": SMTPResponse(550, "not available"),
            "later@example.com": SMTPResponse(450, "try later"),
        },
        "ok",
    )
    job = await claim()
    await worker.process_task(job.id)
    url = f"/api/v1/tasks/{job.id}/retry-rejected"
    responses = await asyncio.gather(*(client.post(url) for _ in range(4)))
    assert all(r.status_code == 200 for r in responses)
    ids = {r.json()["task_id"] for r in responses}
    assert len(ids) == 1
    followup = await claim()
    assert str(followup.id) in ids and await claim() is None
    async with database() as db:
        child = await db.get(EmailTask, followup.id)
        assert child.requested_smtp_id == smtp.id and child.to_addrs == []
        assert child.cc_addrs is None and child.bcc_addrs == ["later@example.com"]
    smtp_mock.return_value = ({}, "accepted")
    await worker.process_task(followup.id)
    call = smtp_mock.await_args
    assert call.kwargs["recipients"] == ["later@example.com"]
    msg = call.args[0]
    assert "later@example.com" not in str(msg)
    assert msg["Subject"] == "original" and "original body" in msg.get_content()
    assert msg["Message-ID"] == f"<{followup.id}@example.com>"
    async with database() as db:
        original = await db.get(EmailTask, job.id)
        assert original.status == "partial" and original.retry_task_id == followup.id
        assert (await db.get(EmailTask, followup.id)).status == "sent"


@pytest.mark.parametrize(("code", "state"), [(450, "retry"), (550, "failed")])
async def test_all_recipients_refused(smtp_mock, configure, enqueue, claim, database, code, state):
    await configure()
    await enqueue()
    smtp_mock.side_effect = aiosmtplib.errors.SMTPRecipientsRefused(
        [
            aiosmtplib.errors.SMTPRecipientRefused(code, "rejected", "test@example.com"),
        ]
    )
    job = await claim()
    await worker.process_task(job.id)
    async with database() as db:
        record = await db.get(EmailTask, job.id)
        assert record.status == state and not record.sent_at
        assert record.rejected_recipients["test@example.com"]["code"] == code
        assert record.delivery_started_at is None


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (aiosmtplib.errors.SMTPConnectTimeoutError("unreachable"), "retry"),
        (aiosmtplib.errors.SMTPReadTimeoutError("no acknowledgment"), "uncertain"),
        (aiosmtplib.errors.SMTPServerDisconnected("lost"), "uncertain"),
    ],
)
async def test_ambiguous_submission_never_requeued(
    smtp_mock, configure, enqueue, claim, database, error, expected
):
    await configure()
    await enqueue()
    smtp_mock.side_effect = error
    job = await claim()
    await worker.process_task(job.id)
    async with database() as db:
        record = await db.get(EmailTask, job.id)
        assert record.status == expected and not record.sent_at
        assert (record.delivery_started_at is not None) == (expected == "uncertain")
        assert record.error


async def test_concurrent_default_assignment_keeps_one_usable_route(
    client,
    database,
    configure,
    project,
):
    await configure()
    candidates = [await configure(is_default=False) for _ in range(3)]
    responses = await asyncio.gather(
        *(client.put(f"/api/v1/config/smtp/{c.id}", json={"is_default": True}) for c in candidates)
    )
    assert any(r.status_code == 200 for r in responses)
    assert all(r.status_code in (200, 409) for r in responses)
    async with database() as db:
        current = await smtp_service.get_default_config(db, project.id)
        assert current.id in {c.id for c in candidates}
        configs = await smtp_service.list_smtp_configs(db, project.id)
        assert sum(c.is_default for c in configs) == 1


async def test_admin_stop_between_claim_and_reservation(
    smtp_mock, database, configure, enqueue, claim, project
):
    await configure()
    job = await enqueue()
    first = await claim()
    async with database() as db:
        await project_service.update_project(db, project.id, is_active=False)
    await worker.process_task(job.id, first.claim_id)
    assert not smtp_mock.called and await claim() is None
    async with database() as db:
        item = await db.get(EmailTask, job.id)
        assert item.status == "retry" and item.retry_count == 0 and item.claim_id is None
        await project_service.update_project(db, project.id, is_active=True)
    second = await claim()
    await worker.process_task(second.id, second.claim_id)
    assert smtp_mock.await_count == 1


async def test_unfinished_legacy_template_cannot_bind_to_replacement(
    smtp_mock, client, configure, enqueue, claim
):
    await configure()
    job = await enqueue(template_id="old", body_text=None, body_html=None, max_retries=0)
    response = await client.post(
        "/api/v1/templates",
        json={
            "name": "old",
            "subject": "new",
            "body_html": "<p>new</p>",
        },
    )
    assert response.status_code == 201
    await worker.process_task((await claim()).id)
    assert not smtp_mock.called
    assert (await client.get(f"/api/v1/tasks/{job.id}")).json()["status"] == "failed"


async def test_claim_and_cancel_cannot_both_succeed(smtp_mock, database, project, enqueue, claim):
    async def cancel(job_id):
        async with database() as db:
            return await task_service.cancel_task(db, job_id, project.id)

    for _ in range(4):
        job = await enqueue()
        leased, (cancelled, _) = await asyncio.gather(claim(), cancel(job.id))
        assert cancelled == (leased is None)
        async with database() as db:
            state = (await db.get(EmailTask, job.id)).status
            assert state == ("cancelled" if cancelled else "processing")
    assert not smtp_mock.called


async def test_deleted_route_cannot_receive_followup(
    smtp_mock,
    configure,
    enqueue,
    claim,
    database,
    client,
):
    await configure()
    explicit = await configure(is_default=False)
    await enqueue(smtp_config_id=explicit.id, to_addrs=["ok@example.com", "later@example.com"])
    smtp_mock.return_value = ({"later@example.com": SMTPResponse(450, "try later")}, "ok")
    job = await claim()
    await worker.process_task(job.id)
    async with database() as db:
        await smtp_service.delete_smtp_config(db, explicit.id)
    response = await client.post(f"/api/v1/tasks/{job.id}/retry-rejected")
    assert response.status_code == 400 and await claim() is None
    assert smtp_mock.await_count == 1
