import asyncio

import aiosmtplib
import pytest
from sqlalchemy import event

from app.config import settings
from app.core.outbound import InvalidDestination
from app.db import session
from app.models import EmailTask
from app.services import project_service, smtp_service
from app.worker import loop, smtp_transport

_real_send = smtp_transport.send


@pytest.mark.parametrize(
    "case,expected",
    [
        ("auth_timeout", "retry"),
        ("auth_535", "failed"),
        ("rcpt_drop", "retry"),
        ("drop_before_354", "retry"),
        ("denied_451", "partial"),
        ("denied_lost", "uncertain"),
        ("utf8", "sent"),
        ("no_utf8", "failed"),
        ("bad_ack", "uncertain"),
        ("partial_quit", "partial"),
        ("ack_missing", "uncertain"),
        ("quit_timeout", "sent"),
        ("data_554", "failed"),
        ("data_451", "retry"),
        ("normal", "sent"),
    ],
)
async def test_smtp_phase(case, expected, configure, enqueue, claim, database, monkeypatch):
    """只记录命令名，不记录 AUTH 参数或邮件内容。"""
    commands = []
    international = case in {"utf8", "no_utf8"}
    mixed = case in {"denied_451", "denied_lost"}
    envelopes, bodies = [], []
    handlers = set()
    release = asyncio.Event()

    async def receive(reader, writer):
        handlers.add(asyncio.current_task())
        recipients = []
        envelopes.append(recipients)
        try:
            writer.write(b"220 sink.invalid ESMTP\r\n")
            while raw := await reader.readline():
                command = raw.split()[0].decode().upper()
                commands.append(command)
                reply = b"250 ok\r\n"
                if command == "EHLO":
                    extensions = b"250-SMTPUTF8\r\n" if case == "utf8" else b""
                    reply = b"250-localhost\r\n" + extensions + b"250 AUTH PLAIN\r\n"
                elif command == "MAIL" and international:
                    commands.append(
                        "UTF8" if b"SMTPUTF8" in raw and "销售".encode() in raw else "ASCII"
                    )
                elif command == "AUTH":
                    if case == "auth_timeout":
                        await release.wait()
                        return
                    reply = b"535 auth denied\r\n" if case == "auth_535" else b"235 ok\r\n"
                elif command == "RCPT":
                    if case == "rcpt_drop":
                        return
                    recipients.append(raw.split(b"<")[-1].split(b">")[0].decode())
                    if b"denied@" in raw or b"blocked@" in raw:
                        reply = b"550 denied\r\n"
                elif command == "DATA":
                    if case == "drop_before_354":
                        return
                    writer.write(b"354 send\r\n")
                    await writer.drain()
                    body = await reader.readuntil(b"\r\n.\r\n")
                    # 仅保留合成测试报文的判定结果。
                    bodies.append(
                        (b"Bcc:" not in body and b"hidden@" not in body, "销售".encode() in body)
                    )
                    if case == "denied_lost":
                        return
                    if case == "ack_missing":
                        await release.wait()
                        return
                    reply = {
                        "data_554": b"554 denied\r\n",
                        "data_451": b"451 later\r\n",
                        "bad_ack": b"unexpected response\r\n",
                    }.get(case, b"250 queued\r\n")
                    if case == "denied_451" and len(envelopes) == 1:
                        reply = b"451 later\r\n"
                    commands.append("DATA:" + reply[:3].decode())
                elif command == "QUIT":
                    if case in {"quit_timeout", "partial_quit"}:
                        await release.wait()
                        return
                    writer.write(b"221 bye\r\n")
                    return
                writer.write(reply)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(asyncio.current_task())

    server = await asyncio.start_server(receive, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(settings, "smtp_trusted_endpoints", f"127.0.0.1:{port}")
        monkeypatch.setattr(settings, "smtp_timeout", 1.5)
        monkeypatch.setattr(smtp_transport, "send", _real_send)
        await configure(
            host="127.0.0.1",
            port=port,
            use_ssl=False,
            use_tls=False,
            from_email="销售@example.com" if international else "test@example.com",
        )
        await enqueue(
            to_addrs=["first@example.com", "denied@example.com"]
            if case == "partial_quit" or mixed
            else ["first@example.com"],
            cc_addrs=["blocked@example.com"] if mixed else None,
            bcc_addrs=["hidden@example.com"] if mixed else None,
        )
        job = await claim()
        try:
            await loop.process_task(job.id, job.claim_id)
            if case == "denied_451":
                async with database() as db:
                    task = await db.get(EmailTask, job.id)
                    assert task.status == "retry" and not task.delivery_started_at
                    assert task.attempt_history[-1]["data_at"]
                    assert set(task.rejected_recipients) == {
                        "denied@example.com",
                        "blocked@example.com",
                    }
                    task.next_retry_at = None
                    await db.commit()
                retry = await claim()
                assert retry.id == job.id
                await loop.process_task(retry.id, retry.claim_id)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(*handlers), timeout=5)
    async with database() as db:
        task = await db.get(EmailTask, job.id)
        assert commands[:2] == ["EHLO", "AUTH"]
        assert ("DATA" in commands) == (
            case not in {"auth_timeout", "auth_535", "rcpt_drop", "no_utf8"}
        )
        assert (task.delivery_started_at is not None) == (
            case
            in {
                "ack_missing",
                "quit_timeout",
                "normal",
                "partial_quit",
                "bad_ack",
                "denied_451",
                "denied_lost",
                "utf8",
            }
        )
        if case in {"quit_timeout", "partial_quit"}:
            assert commands[-2:] == ["DATA:250", "QUIT"]
        if case in ("data_554", "auth_535"):
            assert task.next_retry_at is None and task.retry_count == 1
        if case == "data_554":
            assert task.attempt_history[-1]["data_at"]
        if case == "drop_before_354":
            assert not bodies and task.attempt_history[-1]["data_at"] is None
        if case == "utf8":
            assert "UTF8" in commands and bodies == [(True, True)]
        if case == "no_utf8":
            assert not bodies and task.next_retry_at is None and "SMTPUTF8" in task.error
        if mixed:
            assert task.rejected_recipients["blocked@example.com"]["code"] == 550
            assert all(private for private, _ in bodies)
            if case == "denied_451":
                assert envelopes[1:] == [["first@example.com", "hidden@example.com"]]
            else:
                assert len(envelopes) == 1 and task.next_retry_at is None
        if case == "partial_quit" or mixed:
            assert task.rejected_recipients["denied@example.com"]["code"] == 550
        assert task.smtp_message_id == f"<{task.id}@example.com>"
        assert task.status == expected


async def test_mixed_refusal(smtp_mock, configure, enqueue, claim, client, database):
    await configure()
    await enqueue(to_addrs=["temp@example.com", "perm@example.com"])
    smtp_mock.side_effect = aiosmtplib.errors.SMTPRecipientsRefused(
        [
            aiosmtplib.errors.SMTPRecipientRefused(450, "later", "temp@example.com"),
            aiosmtplib.errors.SMTPRecipientRefused(550, "permanent", "perm@example.com"),
        ]
    )
    job = await claim()
    await loop.process_task(job.id, job.claim_id)
    url = f"/api/v1/tasks/{job.id}"
    state = (await client.get(url)).json()
    response = await client.post(url + "/retry-rejected")
    assert state["status"] == "failed"
    assert (await client.post(url + "/retry-rejected")).json() == response.json()
    assert response.status_code == 200
    assert (await client.post(url + "/retry")).status_code == 400
    followup = await claim()
    async with database() as db:
        assert (await db.get(EmailTask, followup.id)).to_addrs == ["temp@example.com"]


async def test_inactive_default(configure, database, project):
    first = await configure()

    with pytest.raises(InvalidDestination):
        await configure(name="unused", is_active=False, is_default=True)
    async with database() as db:
        active = await smtp_service.get_default_config(db, project.id)
        assert active is not None and active.id == first.id


async def test_delivery_reads_body_only_once(configure, enqueue, claim, database):
    await configure()
    await enqueue(body_html="<p>test</p>")
    observed = []

    def record(conn, cursor, stmt, parameters, context, many):
        if "email_tasks.body_html" in stmt:
            observed.append(stmt)

    engine = session.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        job = await claim()
        assert not observed
        await loop.process_task(job.id, job.claim_id)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(observed) == 1
    async with database() as db:
        task = await db.get(EmailTask, job.id)
        assert task.status == "sent" and task.sent_at == task.result_at


async def test_delete_avoids_loading_messages(configure, enqueue, database, project):
    await configure()
    await enqueue()
    observed = []

    def record(conn, cursor, stmt, parameters, context, many):
        if stmt.startswith("SELECT") and "email_tasks.body_html" in stmt:
            observed.append("body_html")

    engine = session.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        async with database() as db:
            assert await project_service.delete_project(db, project.id)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert observed == []


async def test_project_delete_with_inflight_message(
    smtp_mock, configure, enqueue, claim, database, project
):
    """目标是在 SMTP 提交期间拒绝硬删除，或延迟到投递结果持久化。"""
    started, allow_finish = asyncio.Event(), asyncio.Event()

    async def sending(*args, **kwargs):
        started.set()
        await allow_finish.wait()
        return {}, "accepted"

    smtp_mock.side_effect = sending
    await configure()
    await enqueue(webhook_url="https://example.invalid/events")
    job = await claim()
    task = asyncio.create_task(loop.process_task(job.id, job.claim_id))
    try:
        await asyncio.wait_for(started.wait(), 5)
        async with database() as db:
            deleted = await asyncio.wait_for(project_service.delete_project(db, project.id), 3)
    finally:
        allow_finish.set()
        await asyncio.wait_for(task, 5)
    async with database() as db:
        record = await db.get(EmailTask, job.id)
        assert not deleted
        assert record is not None and record.status == "sent"
        assert loop.post_webhook.await_count == 1
