"""搜索的索引路径和普通路径必须返回相同的文字匹配和总数。"""

import pytest
from sqlalchemy import event, text

from app.db import session
from app.db.search_indexes import ADDRESS_INDEX, install_search_indexes
from app.services import task_service


async def test_search_results_and_optional_indexes(database, project, enqueue):
    first = await enqueue(
        to_addrs=["first@example.org"],
        cc_addrs=["qa_75@example.org"],
        subject="渠道 QA/75%",
        body_html="sensitive",
    )
    second = await enqueue(
        to_addrs=["second@example.org"],
        bcc_addrs=["QA_75@example.org"],
        subject="渠道 qa/75%",
        body_html="sensitive",
    )
    await enqueue(to_addrs=["qaX75@example.org"], subject="渠道 QA/753", body_html="sensitive")
    engine = session.engine
    async with database() as db:
        trgm = await db.scalar(
            text("SELECT EXISTS (SELECT FROM pg_extension WHERE extname='pg_trgm')")
        )
        assert not await db.scalar(ADDRESS_INDEX)

    async def check_pages():
        async with database() as db:
            for page, expected in [(1, [second.id]), (2, [first.id]), (3, [])]:
                results, total = await task_service.list_tasks(
                    db,
                    project_id=project.id,
                    recipient="qa_75",
                    subject="qa/75%",
                    page=page,
                    page_size=1,
                )
                assert total == 2 and [row.id for row in results] == expected
            assert await task_service.list_tasks(db, recipient="absent") == ([], 0)
            assert (await task_service.list_tasks(db, subject="75%"))[1] == 2
            assert (await task_service.list_tasks(db, recipient="qa_75"))[1] == 2
            assert (await task_service.list_tasks(db, recipient="SECOND@"))[1] == 1

    await check_pages()
    if not trgm:
        with pytest.raises(ValueError, match="pg_trgm"):
            await install_search_indexes(engine)
        return
    await install_search_indexes(engine)
    await install_search_indexes(engine)
    async with database() as db:
        assert await db.scalar(ADDRESS_INDEX)
    await check_pages()


async def test_search_reads_summaries_in_one_query(database, enqueue):
    await enqueue(subject="invoice-42", body_html="large response")
    queries = []

    def before_execute(conn, cursor, statement, parameters, context, many):
        if "FROM email_tasks" in statement:
            queries.append(statement)

    engine = session.engine.sync_engine
    event.listen(engine, "before_cursor_execute", before_execute)
    try:
        async with database() as db:
            rows, total = await task_service.list_tasks(db, recipient="test@", subject="invoice")
            assert len(rows) == total == 1
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)
    assert len(queries) == 1 and "body_html" not in queries[0]
