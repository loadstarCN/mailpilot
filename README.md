# Mailpilot

轻量级、自托管的统一邮件发送服务，用于集中管理多个项目的邮件发送任务。

## 功能特性

- **多项目支持** — 每个项目独立的管理密钥、受限发信密钥和 SMTP 配置
- **异步发送** — 基于 asyncio + aiosmtplib，全程非阻塞
- **自动重试** — 指数退避策略，支持配置最大重试次数
- **模板管理** — 受限 Jinja2 语法，入队时保存渲染快照
- **发送频率限制** — 在 PostgreSQL 事务内预留滚动 1 小时和 24 小时额度
- **定时发送** — 提交任务时指定 `scheduled_at` 即可延迟发送
- **入队去重** — 两种发信接口可用 `Idempotency-Key` 按项目合并重复请求
- **Webhook 回调** — 持久化通知和有限重试，使用独立事件编号及投递轮次
- **管理控制台** — 按编号、收件人、主题和日期查任务，查看通道、时间线和回调，支持草稿试渲染及深浅主题
- **单进程部署** — 一个 Uvicorn 进程运行 API、管理端和 Worker，由 systemd 守护

## 技术栈

| 组件 | 选择 |
|------|------|
| Web 框架 | FastAPI |
| 异步 SMTP | aiosmtplib |
| 模板引擎 | Jinja2 |
| 数据库 | PostgreSQL 16 |

## 快速开始

### 环境要求

- Python 3.11+
- PostgreSQL 16

### 安装

```bash
git clone git@github.com:loadstarCN/mailpilot.git
cd mailpilot
python -m venv .venv
source .venv/bin/activate
python -m pip install -c requirements.lock -e .
```

### 配置

```bash
cp -n .env.example .env
python -c "import secrets; print(secrets.token_hex(32))"
```

首次安装请填写 `DATABASE_URL`、随机生成的 `SECRET_KEY` 和 `ADMIN_DEFAULT_PASSWORD`。管理员密码至少 12 个字符且 UTF-8 编码不超过 72 字节。建议为 `SESSION_SECRET_KEY` 独立生成密钥。已有实例升级前先读[部署和换钥指南](docs/deployment.md)，保留原密钥和数据库备份。

### 初始化数据库

```bash
alembic upgrade head
```

### 启动服务

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

在本机访问 `http://localhost:8000/admin/login`，创建项目和默认 SMTP 通道。后台使用 PostgreSQL 的 IANA 时区。管理密钥以密文存储，按项目验证管理员密码后查看。生产环境请通过 [Nginx、HTTPS 与 systemd](docs/deployment.md) 部署。

## API 使用

业务请求用 `X-API-Key` 认证。推荐在项目管理中单独生成发信密钥，管理密钥留给配置维护方。`/health` 和 `/ready` 无需认证。字段说明和迁移注意事项见 [API 对接文档](docs/api.md)。

对同一次业务请求的网络重试使用相同的 `Idempotency-Key`。同一项目同键同内容返回原任务和当前状态，换内容返回 409。不提供时每次都创建独立任务。Webhooks 允许重复和乱序，请按 `event_id` 去重并核对 `delivery_round`，重要结果通过任务查询确认。

### 直接发送邮件

```bash
curl -X POST http://localhost:8000/api/v1/send \
  -H "X-API-Key: your-api-key" \
  -H "Idempotency-Key: notice-72403" \
  -H "Content-Type: application/json" \
  -d '{
    "to": ["user@example.com"],
    "subject": "你好",
    "body_html": "<p>Hello world</p>"
  }'
```

### 使用模板发送

```bash
curl -X POST http://localhost:8000/api/v1/send/template \
  -H "X-API-Key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "to": ["user@example.com"],
    "template": "welcome_email",
    "variables": {"username": "张三", "app_name": "MyApp"}
  }'
```

### 查询任务状态

```bash
curl http://localhost:8000/api/v1/tasks/{task_id} \
  -H "X-API-Key: your-api-key"
```

## API 参考

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/v1/send` | 直接发送邮件 |
| POST | `/api/v1/send/template` | 使用模板发送 |
| GET | `/api/v1/tasks/{id}` | 查询任务状态 |
| GET | `/api/v1/tasks` | 查询任务列表 |
| POST | `/api/v1/tasks/{id}/cancel` | 取消待发送任务 |
| POST | `/api/v1/tasks/{id}/retry?expected_round=1` | 手动重试失败任务，轮次取自 `delivery_round`，冲突返回 409 |
| POST | `/api/v1/tasks/{id}/retry-rejected` | 单独补发临时拒收的收件人 |
| POST | `/api/v1/templates` | 创建模板 |
| GET | `/api/v1/templates` | 列出模板 |
| GET | `/api/v1/templates/{name}` | 获取模板详情 |
| PUT | `/api/v1/templates/{name}` | 更新模板 |
| DELETE | `/api/v1/templates/{name}` | 删除模板 |
| POST | `/api/v1/templates/{name}/preview` | 预览渲染结果 |
| GET | `/api/v1/config/smtp` | 列出 SMTP 配置 |
| POST | `/api/v1/config/smtp` | 添加 SMTP 配置 |
| PUT | `/api/v1/config/smtp/{id}` | 更新 SMTP 配置 |
| POST | `/api/v1/config/smtp/{id}/test` | 测试 SMTP 连接 |
| GET | `/api/v1/stats` | 发送统计 |
| GET | `/api/v1/health` | 进程存活检查 |
| GET | `/api/v1/ready` | 数据库、Worker 与回调调度就绪检查 |

## 开发与测试

```bash
python -m pip install -c requirements.lock -e '.[dev]'
ruff check app tests migrations scripts
python -m pytest -q
```

默认不会访问真实 SMTP 或调用发信接口。要运行数据库用例，请显式将 `MAILPILOT_TEST_DATABASE_URL` 指向专用 PostgreSQL 测试库，使用 `postgresql+asyncpg://` 地址且库名以 `_test` 结尾。用例创建独立 schema 并在结束后清理。更新依赖时执行 `requirements.lock` 文件顶部的生成命令，再重跑测试。

手工压测和发信脚本只适用于独立测试实例。先将本机丢弃式 SMTP 的准确地址加入该实例的 `SMTP_TRUSTED_ENDPOINTS`，再根据脚本说明提供 `MAILPILOT_TEST_API_KEY` 和测试通道 `MAILPILOT_TEST_SMTP_ID`。

单独验证浏览器交互时使用本机专用测试库，Worker 不会启动。测试启动临时回环服务并检查多种宽度、脚本失效、重复操作、筛选与回调分页。

```bash
python -m pip install -c requirements.lock -e '.[dev,browser]'
python -m playwright install --only-shell chromium
python -m pytest -q -W error tests/integration/browser_admin.py
```

测试站点仅在回环地址使用临时 HTTPS 证书。默认使用 Chromium。安装相应 Playwright 浏览器后，可将 `MAILPILOT_TEST_BROWSER` 设为 `firefox` 或 `webkit` 重跑同一组检查。

生产安装、可选的 `pg_trgm` 搜索索引、日志配置和回退步骤见[部署指南](docs/deployment.md)。切换前使用[上线验收清单](docs/release-checklist.md)。

## 设计文档

详细架构设计和数据模型见 [docs/mailpilot-design.md](docs/mailpilot-design.md)。

## License

MIT
