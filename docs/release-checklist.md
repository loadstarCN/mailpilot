# Mailpilot 上线验收清单

适用于单进程 Uvicorn、systemd、Nginx 与 PostgreSQL 16。旧实例常见起点为 `eb5ab6aa208d`，本版本目标为 `b7e2d4c5a621`。实际起点以本机查询为准。详细配置和回退命令见[部署指南](deployment.md)，接口示例见[接入文档](api.md)。

## 放行条件

| 检查项 | 通过标准 | 未通过时的处理 |
| --- | --- | --- |
| 版本一致 | 候选提交包含新迁移、服务代码、模板、静态资源、锁文件和测试。通过相同提交的 CI | 保留现有服务，补齐文件并重新测试 |
| 可恢复 | 保存原提交号、数据库版本、可还原备份、原密钥与旧依赖，已在独立环境验证还原 | 暂缓迁移 |
| 配置有效 | 候选版本的维护检查能读取时区，解密所有 SMTP 密文和已有管理密钥，摘要匹配 | 核对密钥和配置。换钥按部署指南执行 |
| 调用方兼容 | 手动重试读取 `delivery_round` 后传入 `expected_round`，能处理 409。回调按 `event_id` 去重，处理提前到达和乱序 | 先升级接收方。已登记且尚未绑定任务时临时返回 503 |
| 发送通道 | 使用默认路由的项目均有启用的默认项。国际化信封地址使用支持 SMTPUTF8 的通道 | 在后台逐一核对连接、账号与默认项 |
| 维护窗口 | 暂停上游入队，确认在途任务的处理状态。所有旧 Worker 已停止后才执行数据库迁移 | 有未确认的发送时先核对服务商记录，避免盲目重发 |
| 服务健康 | 目标版本和数据库匹配，本地冒烟、HTTPS 登录和代表性项目查询成功，静态资源可用 | 按发布脚本的失败阶段处理，保持上游暂停 |
| 运维可观测 | 能看到回调扫描、到期积压、最近异常和实时连接。代理访问日志不记录查询串和凭据 | 修改访问日志格式和代理缓冲，核对实际输出 |

## 切换前

在原实例只读核对版本和工作树。主分支推送可能自动触发生产部署，先安排维护窗口。首次安装从[首次安装](deployment.md#首次安装)开始。

```bash
cd /var/www/mailpilot
git rev-parse HEAD
git status --short
readlink -f venv
venv/bin/python -m alembic current
```

在部署副本中使用目标源码、匹配的密钥和独立数据库。禁止副本的 Worker 向真实收件人发送邮件或触发真实业务回调。先在副本验证维护命令、迁移耗时及剩余磁盘空间，查看 `alembic check` 是否无差异。下列查询适用于升级前版本和目标版本，不输出邮件内容或凭据。

```sql
SHOW TIME ZONE;
SELECT version_num FROM alembic_version;
SELECT status, count(*) FROM email_tasks
 WHERE status IN ('pending','processing','retry','uncertain') GROUP BY status;
SELECT p.id FROM projects p
 WHERE p.is_active AND NOT EXISTS (
   SELECT 1 FROM smtp_configs s
    WHERE s.project_id = p.id AND s.is_active AND s.is_default
 );
```

对已有 `webhook_events` 表的实例额外核对回调。待处理事件随数据库保留，降级前必须处理完毕。

```sql
SELECT count(*) FILTER (WHERE finished_at IS NULL) AS pending,
       count(*) FILTER (WHERE finished_at IS NULL AND next_attempt_at <= now()) AS due,
       count(*) FILTER (WHERE finished_at IS NOT NULL AND last_error IS NOT NULL) AS failed
  FROM webhook_events;
```

## 切换与恢复流量

1. 使用[候选版本和切换步骤](deployment.md#候选版本和切换)。自动流程先安装候选依赖、校验密钥、确认 Git 快进无冲突，停服后迁移并检查，再切换环境和启动服务。可选搜索索引可以稍后安装。
2. 在部署机核对以下结果。服务应为 `active`，迁移应为 `b7e2d4c5a621` 且无模型差异，凭据检查和冒烟检查均成功。

```bash
cd /var/www/mailpilot
systemctl is-active mailpilot
venv/bin/python -m alembic current
venv/bin/python -m alembic check
venv/bin/python -m app.maintenance check
venv/bin/python scripts/smoke.py
```

3. 通过正式 HTTPS 域名访问 `/api/v1/ready` 和 `/admin/login`。登录后验证任务检索、模板预览、监控页连接及异常入口。至少用一个现有项目的密钥查询已知任务，避免在命令行、工单或日志中记录密钥。
4. 在有授权的受控收件箱和回调接收端完成一次真实通道验收。核对 SMTP 接收、收件箱结果和事件去重。恢复上游后观察队列、回调最早到期时间、拒收与待核实任务。
5. 保留备份和上一套依赖。若发布后出现不明投递，暂停入队，按任务号、轮次、Message-ID 及服务商记录对账。不要自动恢复旧数据库或重放原请求。

## 需要回退时

先阅读[失败处理和回退](deployment.md#失败处理和回退)。回退到 `eb5ab6aa208d` 会移除幂等映射、回调历史、轮次与新字段，并将管理密钥还原为明文。确认现状已备份、待处理回调已清零、旧代码能处理当前任务状态之后，再使用当前迁移代码执行回退。数据库快照恢复还需要单独核对快照之后已经发生的 SMTP 提交与外部业务通知。
