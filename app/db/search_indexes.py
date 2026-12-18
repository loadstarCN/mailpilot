"""可选的 PostgreSQL 模糊检索加速。扩展由数据库管理员安装，应用无需扩展权限。"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

INDEXES = {
    "idx_tasks_subject_trgm": "subject",
    "idx_tasks_addresses_trgm": "mp_addresses_v1(to_addrs, cc_addrs, bcc_addrs)",
}

# PostgreSQL 通用 array_to_string 支持按时区格式化的类型，不能直接作表达式索引。
# 将参数限制为本表的 varchar 数组并固定分隔符，结果只取决于输入地址。
FUNCTION = r"""
CREATE OR REPLACE FUNCTION mp_addresses_v1(varchar[], varchar[], varchar[])
RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT pg_catalog.array_to_string(
    coalesce($1, '{}'::varchar[]) || coalesce($2, '{}'::varchar[]) || coalesce($3, '{}'::varchar[]),
    E'\n'
) $$
"""

ADDRESS_INDEX = text("""
    SELECT EXISTS (
        SELECT FROM pg_index
        WHERE indexrelid = to_regclass('idx_tasks_addresses_trgm')
          AND indrelid = 'email_tasks'::regclass AND indisvalid
    )
""")


async def install_search_indexes(engine: AsyncEngine) -> None:
    # 分开创建，避免长时间锁住发件队列。若并发建索引中途退出，重跑时仅清理无效项。
    async with engine.connect() as connection:
        conn = await connection.execution_options(isolation_level="AUTOCOMMIT")
        schema = await conn.scalar(
            text("""
            SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON e.extnamespace=n.oid
            WHERE e.extname='pg_trgm'
        """)
        )
        if not schema:
            raise ValueError("未安装 pg_trgm。可继续使用普通搜索，或请数据库管理员安装后重试。")
        namespace = conn.dialect.identifier_preparer.quote_schema(schema)
        await conn.exec_driver_sql(FUNCTION)
        for name, expression in INDEXES.items():
            valid = await conn.scalar(
                text("""
                SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)
                    AND indrelid='email_tasks'::regclass
            """),
                {"name": name},
            )
            if valid:
                continue
            if valid is False:
                await conn.exec_driver_sql(f"DROP INDEX CONCURRENTLY {name}")
            await conn.exec_driver_sql(
                f"CREATE INDEX CONCURRENTLY {name} ON email_tasks "
                f"USING gin ({expression} {namespace}.gin_trgm_ops)"
            )
        await conn.exec_driver_sql("ANALYZE email_tasks")
