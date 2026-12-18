import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

from sqlalchemy import event

from app.models import EmailTask
from app.services import stats_service, task_service, template_service


async def test_shared_snapshot_and_delayed_queue(database, project, monkeypatch):
    now = datetime.now(timezone.utc)
    async with database() as db:
        for status, scheduled_at in [
            ("pending", None),
            ("pending", now + timedelta(days=2)),
            ("sent", None),
            ("cancelled", None),
            ("retry", None),
        ]:
            db.add(
                EmailTask(
                    project_id=project.id,
                    subject="test",
                    to_addrs=["demo@example.com"],
                    status=status,
                    created_at=now - timedelta(hours=1),
                    scheduled_at=scheduled_at,
                )
            )
        await db.commit()
    query = AsyncMock(wraps=stats_service.get_queue_depth)
    monkeypatch.setattr(stats_service, "get_queue_depth", query)

    async def snapshot():
        async with database() as db:
            return await stats_service.queue_snapshot(db)

    a, b, c = await asyncio.gather(snapshot(), snapshot(), snapshot())
    assert a == b == c
    assert query.await_count == 1
    assert a[0] == {"pending": 2, "retry": 1, "processing": 0, "delayed": 2, "scheduled": 1}


async def test_ranking_and_empty_smtp_health(database, project, configure):
    channel = await configure()
    now = datetime.now(timezone.utc)
    async with database() as db:
        empty = (await stats_service.get_smtp_health(db))[0]
        assert empty["success_rate"] is None and empty["total"] == 0
        for status in ["sent", "partial", "failed", "pending", "cancelled", "uncertain"]:
            db.add(
                EmailTask(
                    project_id=project.id,
                    smtp_config_id=channel.id,
                    subject="test",
                    to_addrs=["demo@example.com"],
                    status=status,
                    created_at=now - timedelta(days=40),
                    scheduled_at=now + timedelta(hours=1) if status == "pending" else None,
                    sent_at=now if status in {"sent", "partial"} else None,
                    delivery_started_at=now if status == "uncertain" else None,
                )
            )
        await db.commit()
        assert await stats_service.get_project_ranking(db) == [
            {"name": project.name, "total": 2, "success": 1}
        ]
        health = (await stats_service.get_smtp_health(db))[0]
        assert (
            health["total"],
            health["success_rate"],
            health["used_hour"],
            health["used_day"],
        ) == (3, 33.3, 3, 3)


async def test_admin_template_projection(database, project):
    async with database() as db:
        await template_service.create_template(
            db, project.id, name="sample", subject="subject", body_html="<h1>secret</h1>"
        )
        statements = []

        def record(conn, cursor, stmt, parameters, context, many):
            statements.append(stmt)

        engine = database.kw["bind"].sync_engine
        event.listen(engine, "before_cursor_execute", record)
        try:
            rows, total = await template_service.template_summaries(db, project.id, 1)
        finally:
            event.remove(engine, "before_cursor_execute", record)
        assert len(rows) == total == 1
        assert not any(
            col in stmt for col in ("body_html", "body_text", "variables") for stmt in statements
        )


async def test_latest_outcome_and_retry_age(database, project):
    now = datetime.now(timezone.utc)
    async with database() as db:
        for n in range(6):
            failure = EmailTask(
                project_id=project.id,
                to_addrs=["t@example.com"],
                subject="old failure",
                created_at=now - timedelta(days=n + 1),
                result_at=now - timedelta(hours=n + 1),
                status="failed",
            )
            db.add(failure)
        latest = EmailTask(
            project_id=project.id,
            to_addrs=["t@example.com"],
            subject="new incident",
            created_at=now - timedelta(days=40),
            scheduled_at=now - timedelta(minutes=1),
            result_at=now,
            status="uncertain",
            delivery_started_at=now - timedelta(seconds=5),
        )
        db.add(latest)
        await db.commit()
        snapshot = await stats_service.dashboard_snapshot(db, "today")
        assert snapshot["recent"][0]["id"] == latest.id
        assert snapshot["recent"][0]["occurred_at"] == now and snapshot["unresolved"] == 1
        assert (await task_service.retry_task(db, failure.id))[0]
        queue = await stats_service.get_queue_depth(db)
        assert queue["pending"] == 1 and queue["delayed"] == 0 and queue["scheduled"] == 0
