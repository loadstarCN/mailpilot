# Mailpilot 部署和升级

生产环境采用单进程 Uvicorn、systemd、Nginx 和 PostgreSQL 16。GitHub Actions 和本指南使用相同的工作目录 `/var/www/mailpilot`、虚拟环境 `venv`、服务名 `mailpilot` 和回环端口 `8000`。Python 3.11 和 3.12 都在测试矩阵中。

## 已有实例先读

1. 备份数据库和原 `.env`，保留上一版提交号和依赖。生产备份按密钥级别保护。在副本上先演练迁移。旧版若曾使用仓库测试脚本中的项目密钥，请立即在项目管理中重新生成该密钥，更新调用方并检查历史使用。代码删除无法撤销已泄露的密钥。
2. 保留原 `SECRET_KEY`。它用于解密已有 SMTP 密码。新版本要求它和生效的会话密钥各至少 32 字节。原值过短时，按下面的换钥步骤处理，避免只改配置。`SESSION_SECRET_KEY` 可独立轮换，旧会话会失效。旧版公开初始密码已禁止登录，使用本机重置命令恢复。
3. 检查现有 SMTP 配置。默认要求公网地址、加密传输和端口 25、465、587 或 2525。确需内部中继时，使用 `SMTP_TRUSTED_ENDPOINTS` 逐项许可。例如独立测试环境可以填写 `127.0.0.1:2525`。该设置同时允许明文、特殊端口和内部解析，仅供受控服务器使用。回调始终只允许公网 HTTP(S) 地址。
4. 检查已有模板是否在[允许的语法范围](api.md#三模板管理)内。新任务入队时保存正文。升级前未保存正文的模板任务只能在原模板仍可用时渲染，无法从数据库还原已经被覆盖的旧内容。
5. 预留维护窗口并停止所有旧 Worker。迁移会保留同一项目中优先启用、最新的默认配置，其他默认标记清除。旧 `processing` 任务会转成 `uncertain`，先按任务 UUID、收件人和时间核对 SMTP 日志，避免重复发送。新投递的 Message-ID 采用 `<任务UUID@发件域名>`。此前已删除的配置如果外键早已清空，升级不能恢复原通道，请在恢复队列前核实。
6. 涉及任务表的新增索引使用并发构建，失败后可重新执行迁移。字段变更和数据转换仍需表锁。较早的 `61993cb24a06` 迁移含普通索引创建，尚未应用它的大库也须在维护窗口内升级。

## 首次安装

准备可运行 `python3.11 -m venv` 的 Linux 服务器、独立的数据库和有建表权限的账号。用部署账号将 Git 仓库检出到工作目录。服务以非特权用户 `mailpilot` 运行，该用户需要读取源码、模板、静态文件和配置。

```bash
cd /var/www/mailpilot
python3.11 -m venv venv
venv/bin/python -m pip install -c requirements.lock -e .
venv/bin/python -m pip check
umask 077
cp -n .env.example .env
venv/bin/python -c "import secrets; print(secrets.token_hex(32))"
```

在本机编辑 `.env`，填入 `DATABASE_URL`、随机生成的 `SECRET_KEY` 和初始 `ADMIN_DEFAULT_PASSWORD`。建议再独立生成 `SESSION_SECRET_KEY`。数据库地址使用 `postgresql+asyncpg://` 格式，密码中的保留字符须做 URL 编码。文件只允许服务与部署账号读取。初始化密码至少 12 个字符，UTF-8 编码不超过 72 字节。首次登录后改密并清空配置中的初始密码。已有管理员不会被启动过程覆盖。

```bash
venv/bin/alembic upgrade head
venv/bin/alembic check
venv/bin/python -m app.maintenance check
```

## systemd 服务

保存到 `/etc/systemd/system/mailpilot.service`。应用从工作目录读取 `.env`，请勿将秘密写到命令行。

```ini
[Unit]
Description=Mailpilot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=mailpilot
Group=mailpilot
WorkingDirectory=/var/www/mailpilot
ExecStart=/var/www/mailpilot/venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --proxy-headers --forwarded-allow-ips=127.0.0.1 --timeout-graceful-shutdown 10
Restart=on-failure
RestartSec=5
TimeoutStopSec=75
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now mailpilot
venv/bin/python scripts/smoke.py
sudo journalctl -u mailpilot -n 100 --no-pager
```

`GET /api/v1/health` 检查进程存活。`GET /api/v1/ready` 会核对数据库、Worker 状态和最近成功轮询时间，未就绪返回 503。冒烟脚本还检查登录表单和无密钥的任务请求，最多等待约一分钟，不创建邮件。SMTP 可用性需用管理界面的连接测试单独验证。

## Nginx 和 HTTPS

管理会话 Cookie 设有 Secure、HttpOnly 和 SameSite=Strict。必须使用 HTTPS 访问生产管理站点。将示例域名和证书路径换成实际值，确保外部无法直连 Uvicorn。以下配置适用于由该 Nginx 直接接收客户端请求的场景。

```nginx
server {
    listen 80;
    server_name mail.example.com;
    return 301 https://mail.example.com$request_uri;
}

server {
    listen 443 ssl;
    server_name mail.example.com;
    ssl_certificate /etc/letsencrypt/live/mail.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/mail.example.com/privkey.pem;
    client_max_body_size 4m;

    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_read_timeout 200s;
    }

    location = /admin/monitoring/sse {
        proxy_pass http://127.0.0.1:8000;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 90s;
    }
}
```

执行 `sudo nginx -t` 后再 `sudo systemctl reload nginx`。登录后打开监控页，确认 `/admin/monitoring/sse` 持续返回事件或心跳。站点前另有代理时，先限制受信任的代理来源，再配置真实客户端 IP，以便登录节流按客户端生效。

## 更新、发布和故障处理

GitHub Actions 在拉取请求和主分支推送时执行锁定安装、Ruff、迁移往返、PostgreSQL 集成测试和真实进程冒烟检查。仅测试通过的主分支推送进入串行部署。服务器需要访问 Git 远端、更新工作目录和管理对应 systemd 服务的权限。沿用 `SERVER_HOST`、`SERVER_USER`、`SERVER_SSH_KEY` 机密，建议通过可信渠道核对主机指纹并设置 `SERVER_FINGERPRINT`。

流程只快进到经测试且仍为最新的提交。更新依赖后先做只读配置检查，再停服、升级数据库、启动并验证。手动操作时，在已备份且更新到目标提交的工作目录执行同一流程。

```bash
set -e
venv/bin/python -m pip install -c requirements.lock -e .
venv/bin/python -m pip check
venv/bin/python -m app.maintenance check
sudo systemctl stop mailpilot
venv/bin/alembic upgrade head
venv/bin/alembic check
sudo systemctl start mailpilot
venv/bin/python scripts/smoke.py
```

失败时先检查服务日志、`git rev-parse HEAD` 和 `venv/bin/alembic current`。配置检查失败时旧进程可能仍在运行，须核对工作目录和依赖。迁移失败时先保持停服并核实已完成的版本。索引迁移包含独立提交，排除原因后可以重新运行 `upgrade head`。需要回退时，先停止新版本并核对期间已发送的任务，再恢复匹配的代码、依赖、数据库和密钥备份。直接降级会丢失拒收明细、任务归属和发信密钥摘要。恢复旧数据库前需对照 SMTP 记录处理新增和已发送任务，防止队列重放。

## 本机换钥和管理员恢复

- **轮换 SMTP 加密密钥**。先停服并备份，确认原密钥可用。将新随机值写入 `.env` 的 `SECRET_KEY`，在项目根目录执行 `venv/bin/python -m app.maintenance rekey`，按终端提示输入旧密钥。工具在一个事务中锁定配置并逐条解密、重加密和验证。任意一条失败会回滚整批变更，此时也应恢复原配置。成功后执行 `venv/bin/python -m app.maintenance check`，妥善保留与旧备份匹配的原密钥。再执行剩余升级步骤并启动服务。
- **重置已有管理员密码**。在授权服务器终端执行 `venv/bin/python -m app.maintenance reset-admin admin`，最后的 `admin` 替换为实际用户名。命令只更新已有启用账号，改密后原会话失效。

## 队列和回调

`WORKER_CONCURRENCY` 默认为 5，`WORKER_POLL_INTERVAL` 默认为 1 秒，`SMTP_TIMEOUT` 默认为 45 秒且最多 180 秒。调低并发有助于降低同时连接数。每个 SMTP 的滚动小时和 24 小时限额包含已接受、部分接受、在途和窗口内待核实的任务。停用项目会暂停新领取，已经提交给 SMTP 的投递无法撤回。

Worker 每约 30 秒检查超过 5 分钟的领取记录。尚未开始投递的任务可重排，进入发送阶段后结果不明的任务转成 `uncertain`。只为已核实未接受的地址另行提交。`partial` 任务可单独补发临时拒收地址。回调使用独立、有界的内存队列，HTTP 错误和队列溢出记录在日志中。回调不保证送达，业务状态以任务查询为准。
