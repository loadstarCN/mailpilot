import asyncio
from datetime import datetime, timedelta, timezone

import aiosmtplib
import httpx
import pytest
from sqlalchemy import select, update

from app.config import settings
from app.core.outbound import InvalidDestination
from app.models import EmailTask, WebhookEvent
from app.services import project_service, stats_service, task_service
from app.worker import loop, webhooks
from app.worker.state import worker_state


async def test_callback_identity_after_manual_retry(smtp_mock, configure, enqueue, claim, client):
    """目标是让接收端能区分不同投递轮次的通知。"""
    await configure()
    await enqueue(max_retries=0, webhook_url="https://example.invalid/events")
    job = await claim()
    smtp_mock.side_effect = aiosmtplib.errors.SMTPDataError(451, "temporary")
    await loop.process_task(job.id, job.claim_id)
    assert (await client.post(f"/api/v1/tasks/{job.id}/retry")).status_code == 200
    smtp_mock.side_effect = None
    again = await claim()
    await loop.process_task(again.id, again.claim_id)
    a, b = [call.args[1] for call in loop.post_webhook.await_args_list]
    assert a["status"] == "failed" and b["status"] == "sent"
    assert a["task_id"] == b["task_id"] == str(job.id)
    assert a["event_id"] != b["event_id"]
    assert (a["delivery_round"], b["delivery_round"]) == (1, 2)
    assert (await client.get(f"/api/v1/tasks/{job.id}")).json()["delivery_round"] == 2


async def make_event(database, enqueue, claim, configure, *, status=503):
    await configure()
    await enqueue(webhook_url="https://example.invalid/secret?token=hidden")
    job = await claim()
    loop.post_webhook.return_value = status
    await loop.process_task(job.id, job.claim_id)
    async with database() as db:
        return await db.scalar(select(WebhookEvent))


async def make_due(database):
    async with database() as db:
        await db.execute(
            update(WebhookEvent)
            .where(WebhookEvent.finished_at.is_(None))
            .values(next_attempt_at=datetime.now(timezone.utc) - timedelta(minutes=1))
        )
        await db.commit()


async def test_retries_same_event_then_deletes(
    database, enqueue, claim, configure, project, caplog
):
    event = await make_event(database, enqueue, claim, configure)
    assert event.attempts == 1 and event.last_error == "HTTP 503" and not event.finished_at
    assert event.next_attempt_at > datetime.now(timezone.utc)
    assert not await webhooks.dispatch_one(loop._notify_webhook)
    async with database() as db:
        assert not await project_service.delete_project(db, project.id)
        _, pending = await task_service.list_tasks(db, status="callback_pending")
        assert pending == 1
    await make_due(database)
    loop.post_webhook.return_value = 204
    delivered = await asyncio.gather(
        *(webhooks.dispatch_one(loop._notify_webhook) for _ in range(5))
    )
    assert sum(delivered) == 1
    payloads = [call.args[1] for call in loop.post_webhook.await_args_list]
    assert len(payloads) == 2 and payloads[0] == payloads[1]
    assert payloads[0]["event_id"] == str(event.id)
    assert "token=hidden" not in caplog.text and "secret" not in caplog.text
    async with database() as db:
        event = await db.get(WebhookEvent, event.id)
        assert event.attempts == 2 and event.finished_at and not event.last_error
        assert event.next_attempt_at is None
        assert await project_service.delete_project(db, project.id)
        assert await db.scalar(select(WebhookEvent)) is None


@pytest.mark.parametrize("code", [302, 400, 404, 410])
async def test_permanent_callback_failure(database, enqueue, claim, configure, code):
    event = await make_event(database, enqueue, claim, configure, status=code)
    assert event.finished_at and event.attempts == 1 and not event.next_attempt_at
    async with database() as db:
        _, failures = await task_service.list_tasks(db, status="callback_failed")
        assert failures == 1
        assert (await db.get(EmailTask, event.task_id)).status == "sent"


async def test_retries_are_bounded(database, enqueue, claim, configure):
    event = await make_event(database, enqueue, claim, configure, status=429)
    loop.post_webhook.side_effect = httpx.ReadTimeout("sensitive")
    for _ in webhooks.RETRY_SECONDS:
        await make_due(database)
        assert await webhooks.dispatch_one(loop._notify_webhook)
    await make_due(database)
    assert not await webhooks.dispatch_one(loop._notify_webhook)
    async with database() as db:
        event = await db.get(WebhookEvent, event.id)
        assert event.finished_at and event.attempts == 5 and event.last_error == "ReadTimeout"


async def test_expired_final_lease_never_starts_a_sixth_request(
    database, enqueue, claim, configure
):
    event = await make_event(database, enqueue, claim, configure)
    for _ in webhooks.RETRY_SECONDS:
        await make_due(database)
        last, _ = await webhooks._claim(event.id)
    await make_due(database)
    assert not await webhooks.dispatch_one(loop._notify_webhook)
    loop.post_webhook.assert_awaited_once()
    await webhooks._record(last, webhooks.Result())
    async with database() as db:
        event = await db.get(WebhookEvent, event.id)
        assert event.attempts == 5 and event.finished_at and not event.next_attempt_at
        assert event.lease_id is None and "核对接收端" in event.last_error


async def test_invalid_destination_not_retried(database, enqueue, claim, configure):
    loop.post_webhook.side_effect = InvalidDestination("hidden")
    event = await make_event(database, enqueue, claim, configure)
    assert event.last_error == "InvalidDestination" and event.finished_at
    assert not event.next_attempt_at


async def test_restart_and_lease_fencing(database, enqueue, claim, configure):
    event = await make_event(database, enqueue, claim, configure)
    await make_due(database)
    stale, url = await webhooks._claim(event.id)
    assert stale and url
    assert not await webhooks._claim(event.id)
    await make_due(database)
    delivered = asyncio.Event()

    async def notify(*args, **kwargs):
        delivered.set()
        return webhooks.Result()

    restarted = webhooks.Dispatcher(notify)
    try:
        await asyncio.wait_for(delivered.wait(), timeout=5)
    finally:
        await restarted.close()
    await webhooks._record(stale, webhooks.Result(error="HTTP 503", retry=True))
    async with database() as db:
        event = await db.get(WebhookEvent, event.id)
        assert event.finished_at and not event.last_error and not event.next_attempt_at


async def test_recovery_records_uncertain_event_only_once(database, enqueue, claim):
    job = await enqueue(webhook_url="https://example.invalid/events")
    await claim()
    async with database() as db:
        row = await db.get(EmailTask, job.id)
        row.processing_at = row.delivery_started_at = datetime.now(timezone.utc) - timedelta(
            hours=1
        )
        await db.commit()
        await loop.recover_stale_tasks(db)
        await loop.recover_stale_tasks(db)
        events = (await db.scalars(select(WebhookEvent))).all()
        assert len(events) == 1 and events[0].status == "uncertain" and events[0].attempts == 0
    assert await webhooks.dispatch_one(loop._notify_webhook)
    assert loop.post_webhook.await_args.args[1]["status"] == "uncertain"


async def test_no_open_connection_during_webhook(database, enqueue, claim, configure):
    async def deliver(*args, **kwargs):
        assert database.kw["bind"].pool.checkedout() == 0
        return 204

    loop.post_webhook.side_effect = deliver
    event = await make_event(database, enqueue, claim, configure)
    assert event.finished_at and not event.last_error


async def test_no_event_on_temporary_smtp_failure(smtp_mock, database, enqueue, claim, configure):
    smtp_mock.side_effect = aiosmtplib.errors.SMTPDataError(451, "temporary")
    await configure()
    job = await enqueue(webhook_url="https://example.invalid/notify")
    await loop.process_task(job.id, (await claim()).claim_id)
    async with database() as db:
        assert await db.scalar(select(WebhookEvent)) is None
    loop.post_webhook.assert_not_awaited()


async def test_callback_before_response_keeps_same_event(
    client, database, configure, claim, monkeypatch
):
    """模拟文档中的接入方式，在收到 task_id 前为已预登记的业务请求返回 503。"""
    await configure()
    create = task_service.create_task
    committed, respond = asyncio.Event(), asyncio.Event()
    registered = {"https://example.invalid/status/local-123": None}
    accepted = set()

    async def pause_response(*args, **kwargs):
        task = await create(*args, **kwargs)
        committed.set()
        await respond.wait()
        return task

    async def receive(url, payload):
        if url not in registered:
            return 404
        if registered[url] is None:
            return 503
        if registered[url] != payload["task_id"]:
            return 403
        accepted.add(payload["event_id"])
        return 204

    monkeypatch.setattr(task_service, "create_task", pause_response)
    loop.post_webhook.side_effect = receive
    url = next(iter(registered))
    sending = asyncio.create_task(
        client.post(
            "/api/v1/send",
            json={
                "to": ["test@example.com"],
                "subject": "invoice",
                "body_text": "text",
                "webhook_url": url,
            },
        )
    )
    try:
        await asyncio.wait_for(committed.wait(), timeout=5)
        job = await claim()
        await loop.process_task(job.id, job.claim_id)
        assert not sending.done() and not accepted
        async with database() as db:
            event = await db.scalar(select(WebhookEvent))
            assert not event.finished_at and event.last_error == "HTTP 503"
    finally:
        respond.set()
        response = await sending
    assert response.status_code == 200
    registered[url] = response.json()["task_id"]
    await make_due(database)
    assert await webhooks.dispatch_one(loop._notify_webhook)
    assert not await webhooks.dispatch_one(loop._notify_webhook)
    assert accepted == {str(event.id)} and loop.post_webhook.await_count == 2


async def test_readiness_tracks_dispatcher_and_recovery(
    configure, enqueue, database, client, monkeypatch
):
    await configure()
    await enqueue(webhook_url="https://example.invalid/status")
    dispatch = webhooks.dispatch_one
    loop.post_webhook.return_value = 503

    async def outage(*args, **kwargs):
        raise RuntimeError("dispatcher outage")

    monkeypatch.setattr(webhooks, "dispatch_one", outage)
    monkeypatch.setattr(settings, "worker_poll_interval", 0.05)
    job = asyncio.create_task(loop.worker_loop())
    try:
        async with asyncio.timeout(5):
            while True:
                async with database() as db:
                    event = await db.scalar(select(WebhookEvent))
                if event and worker_state.last_poll and worker_state.callbacks.errors:
                    break
                await asyncio.sleep(0.05)
        assert event.attempts == 0 and not event.finished_at
        assert (await client.get("/api/v1/ready")).status_code == 503
        assert (await client.get("/api/v1/health")).status_code == 200
        await make_due(database)
        async with database() as db:
            assert await stats_service.oldest_callback_delay(db) >= 59
        monkeypatch.setattr(webhooks, "dispatch_one", dispatch)
        loop._dispatcher.wake.set()
        async with asyncio.timeout(5):
            while True:
                async with database() as db:
                    event = await db.scalar(select(WebhookEvent))
                if event.attempts and worker_state.callbacks.healthy:
                    break
                await asyncio.sleep(0.05)
        assert worker_state.callbacks.errors == 0
        assert event.last_error == "HTTP 503" and not event.finished_at
        assert (await client.get("/api/v1/ready")).status_code == 200
    finally:
        worker_state.running = False
        await asyncio.wait_for(job, timeout=8)
