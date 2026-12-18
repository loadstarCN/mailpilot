# Mailpilot 部署和升级

生产环境采用单进程 Uvicorn、systemd、Nginx 和 PostgreSQL 16。GitHub Actions 和本指南使用相同的工作目录 `/var/www/mailpilot`、虚拟环境 `venv`、服务名 `mailpilot` 和回环端口 `8000`。测试矩阵覆盖 Python 3.11、3.12 和 3.13。正式切换前按[上线验收清单](release-checklist.md)逐项确认。

## 已有实例先读

1. 备份数据库和原 `.env`，保留上一版提交号和依赖。生产备份按密钥级别保护。在副本上先演练迁移。旧版若曾使用仓库测试脚本中的项目密钥，请立即在项目管理中重新生成该密钥，更新调用方并检查历史使用。代码删除无法撤销已泄露的密钥。
2. 保留原 `SECRET_KEY`。它用于解密已有 SMTP 密码和新版项目管理密钥。新版本要求它和生效的会话密钥各至少 32 字节。原值过短时，按下面的换钥步骤处理，避免只改配置。`SESSION_SECRET_KEY` 可独立轮换，旧会话会失效。旧版公开初始密码已禁止登录，使用本机重置命令恢复。
3. 检查现有 SMTP 配置。默认要求公网地址、加密传输和端口 25、465、587 或 2525。确需内部中继时，使用 `SMTP_TRUSTED_ENDPOINTS` 逐项许可。例如独立测试环境可以填写 `127.0.0.1:2525`。该设置同时允许明文、特殊端口和内部解析，仅供受控服务器使用。回调始终只允许公网 HTTP(S) 地址。
4. 检查已有模板是否在[允许的语法范围](api.md#三模板管理)内。新任务入队时保存正文。升级前未保存正文的模板任务只能在原模板仍可用时渲染，无法从数据库还原已经被覆盖的旧内容。
5. 预留维护窗口并停止所有旧 Worker。迁移会保留同一项目中优先启用、最新的默认配置，其他默认标记清除。旧 `processing` 任务会转成 `uncertain`，先按任务 UUID、收件人和时间核对 SMTP 日志，避免重复发送。新投递的 Message-ID 采用 `<任务UUID@发件域名>`。此前已删除的配置如果外键早已清空，升级不能恢复原通道，请在恢复队列前核实。
6. 本次加入的到期索引和字段变更在同一事务内执行，构建期间会阻塞任务表写入。可选的搜索索引在上线后并发构建。较早的 `61993cb24a06` 迁移含普通索引创建，尚未应用它的大库也须在维护窗口内升级。

## 本次升级清单

1. 先在副本上执行 `SHOW TIME ZONE`。后台列表、创建日期筛选和日历统计统一采用 PostgreSQL 会话的 IANA 时区，例如 `Asia/Shanghai` 或 `UTC`。发布预检 `python -m app.maintenance check` 和服务启动都会校验时区。更改时区后重启以更新连接池。
2. 记录旧版本的 `alembic current`、提交号和密钥备份。`eb5ab6aa208d` 是本轮改动前的迁移版本，目标为 `b7e2d4c5a621`。预先核查停用的默认通道、没有可用默认通道的项目，以及 `processing`、`uncertain` 任务。
3. 提前升级回调接收方。支持新字段 `event_id` 和 `delivery_round`，允许同一任务不同轮次的结果，能够处理重复与乱序。回调可能先于入队响应送达。业务方应先登记本地请求，对已登记且尚未绑定任务的事件暂时返回 503，并保留主动对账。对失败任务手动重试时传入 `expected_round`，省略时只匹配第一轮。客户端重试入队时可主动发送 `Idempotency-Key`，详见 [API 文档](api.md)。
4. 停止旧进程再迁移。使用本次提交的 `requirements.lock` 安装依赖，包括时区数据和本地 Markdown 渲染器。迁移管理密钥需要连接数据库和原服务配置，不支持通过 `alembic --sql` 生成离线脚本。
5. 升级后执行 `alembic check`、`python -m app.maintenance check` 和本机冒烟检查。确认原项目凭据仍能查询任务。检查项目页的默认通道提醒、待核实任务和回调状态。首次上线时，历史结果不补发回调，历史缺失的 Message-ID 不会自动推算。

| 迁移 | 正向变更 | 降级影响 |
| --- | --- | --- |
| `f6ac1d628b01` | 区分 SMTP 预留与提交，记录最后一次发件信息和最多 20 条失败摘要。移除已停用通道的默认标记，新增约束 | 删除新增字段。已清除的错误默认标记不会恢复。对正在处理的任务保守保留提交标记 |
| `8ad2f4f7b9f1` | 逐项校验并加密原管理密钥，以摘要进行 API 鉴权，既有客户端的密钥值不变 | 需要对应的 `SECRET_KEY`，校验后把管理密钥还原为旧表所需的明文。降级后的数据库和备份须按密钥级别保护 |
| `10e6bc09a45e` | 增加投递轮次、幂等映射及持久化回调表。原任务从第 1 轮开始记录 | 有未完成回调时拒绝降级。降级会删除幂等映射、历史事件和轮次，重放旧请求可能重复发信 |
| `b7e2d4c5a621` | 增加通道版本号、投递通道绑定、重新入队时间和到期索引。活跃任务沿用已绑定的通道 | 降级前校验密文、摘要和待处理回调。为避免静默切换，活跃及失败任务已绑定的通道将保留为指定通道。移除可选搜索索引和辅助函数，不删除扩展 |

从 `eb5ab6aa208d` 到目标版本的升级或降级在同一事务中完成。密钥校验失败、管理密钥摘要损坏、降级前仍有待处理回调都会中止相应迁移。正确执行的降级也会移除新功能数据，请先备份。更早迁移中的并发索引有独立的提交边界。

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
ExecStart=/var/www/mailpilot/venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-access-log --proxy-headers --forwarded-allow-ips=127.0.0.1 --timeout-graceful-shutdown 10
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

`GET /api/v1/health` 检查进程存活。`GET /api/v1/ready` 会核对数据库、Worker 状态和最近成功轮询时间。回调调度器尚未成功扫描或距上次成功扫描已达 30 秒也返回 503。外部回调目标的错误由事件记录跟踪。冒烟脚本还检查登录表单、响应头、无密钥的任务请求，以及公共脚本和样式的文件内容与响应类型，最多等待约一分钟，不创建邮件。SMTP 可用性需用管理界面的连接测试单独验证。

## Nginx 和 HTTPS

管理会话 Cookie 设有 Secure、HttpOnly 和 SameSite=Strict。必须使用 HTTPS 访问生产管理站点。将示例域名和证书路径换成实际值，确保外部无法直连 Uvicorn。以下配置适用于由该 Nginx 直接接收客户端请求的场景。`log_format` 放在 `http` 块中。两个虚拟主机都记录不含查询参数的 `$uri`，避免日志写入旧搜索链接中的地址、主题。同步检查 CDN、网关和 APM 的请求正文、查询串、Referer 与鉴权头采集设置。

```nginx
log_format mailpilot_safe '$remote_addr [$time_local] "$request_method $uri $server_protocol" '
                          '$status $body_bytes_sent $request_time';

server {
    listen 80;
    server_name mail.example.com;
    access_log /var/log/nginx/mailpilot.access.log mailpilot_safe;
    return 301 https://mail.example.com$request_uri;
}

server {
    listen 443 ssl;
    server_name mail.example.com;
    access_log /var/log/nginx/mailpilot.access.log mailpilot_safe;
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

## 搜索与可选索引

管理端通过 POST 提交收件人、主题，分页和返回链接只携带当前会话有效的随机编号。筛选内容在单进程内最多保存 15 分钟和 512 组，退出登录或修改密码时清除当前会话的筛选。重启、过期或被淘汰后需重新查询。旧版含查询内容的链接会被重定向。使用上面的访问日志配置，避免第一次请求已经被记录。

普通搜索不依赖扩展。需要加速大量邮件中的地址和主题子串检索时，由数据库管理员在目标数据库中执行 `CREATE EXTENSION IF NOT EXISTS pg_trgm;`。应用数据库账号需要能在当前 schema 创建辅助函数和在任务表创建索引。迁移完成后在项目目录执行以下命令，预留额外磁盘和 I/O。

```bash
venv/bin/python -m app.maintenance index-search
venv/bin/python -m alembic check
```

命令并发建立 `idx_tasks_addresses_trgm` 和 `idx_tasks_subject_trgm`，可以重跑以恢复中断的构建，无需重启。索引有效后应用自动启用地址加速。短于 3 个字符或非常常见的搜索词仍可能全表扫描，可配合项目和日期过滤。

## 更新、发布和故障处理

GitHub Actions 在拉取请求和主分支推送时执行锁定安装、Ruff、迁移往返、PostgreSQL 集成测试、JavaScript 语法和真实进程冒烟检查。Python 3.12 任务另测可选搜索索引、Chromium 响应式布局和关键操作。仅测试通过的主分支推送进入串行部署。服务器需要访问 Git 远端、更新工作目录和管理对应 systemd 服务的权限。沿用 `SERVER_HOST`、`SERVER_USER`、`SERVER_SSH_KEY` 机密，建议通过可信渠道核对主机指纹并设置 `SERVER_FINGERPRINT`。

### 候选版本和切换

部署脚本保持 systemd 的工作目录与启动路径不变。工作流先校验目标提交并在 `.releases/<提交号>.<随机后缀>/` 解包独立候选版本。通过原解释器创建新虚拟环境，安装并检查候选依赖。候选目录以符号链接读取工作目录中的 `.env`，预检不改动正在服务的模板、静态资源或虚拟环境。部署账号需要创建目录及符号链接的权限，服务账号需要对候选目录及其父目录有读取和遍历权限。请预留两套以上源码和依赖的磁盘空间，禁止通过 Web 暴露仓库目录。

预检后会再次拉取 `main` 并核对提交号。若提交已过时则退出。在停服前演练 Git 快进，检查与本地未跟踪文件或目录的冲突。确认目标有效后停止旧服务，在候选版本中执行迁移、模型检查和密钥检查，再将工作目录快进到目标提交。原 `venv` 会移至本次候选目录的 `previous-venv`，工作目录中的 `venv` 改为指向新环境的符号链接。服务启动后检查就绪、登录、鉴权、静态资源和 systemd 状态。

需要手动发布时，先按升级清单备份，在部署机上以具有相同权限的账号执行以下步骤。将 `RELEASE_SHA` 设置为已通过测试的完整 40 位提交号。

```bash
set -eu
cd /var/www/mailpilot
git fetch --no-tags origin main
test "$(git rev-parse FETCH_HEAD)" = "$RELEASE_SHA"
git diff --quiet HEAD --
git merge-base --is-ancestor HEAD "$RELEASE_SHA"
test ! -L .releases
mkdir -p .releases
candidate=$(mktemp -d "$PWD/.releases/$RELEASE_SHA.XXXXXXXX")
git archive --format=tar --output="$candidate/release.tar" "$RELEASE_SHA"
tar -xf "$candidate/release.tar" -C "$candidate"
venv/bin/python "$candidate/scripts/deploy.py" "$RELEASE_SHA"
```

### 失败处理和回退

记录工作流日志中的 `phase`、`previous`、`target` 和 `candidate`。用 `git rev-parse HEAD`、`readlink -f venv`、候选版本的 `venv/bin/python -m alembic current` 和 `journalctl -u mailpilot` 交叉检查。自动发布不会恢复旧数据库或重启旧 Worker。

| 失败阶段 | 处理 |
| --- | --- |
| prepare / preflight | 旧服务尚未被发布脚本停止。检查依赖、磁盘空间、目录权限、密文及原密钥，排除原因后重新生成候选版本 |
| stop / migrate | 确认服务已停止，记录实际数据库版本。保留候选目录，在副本上复现后修复并继续升级。更早版本的并发索引可能已独立提交 |
| switch | 保持停服。核对数据库、Git 和两套 venv 的实际位置，若缺少工作目录链接，先恢复与当前代码匹配的环境，再进行检查 |
| start / smoke | 脚本会尝试停止新服务。确认停服并核对其间已领取、已接受及待核实任务，处理异常后再启动。不要直接重放队列 |

优先在副本上修复并前进升级。必须回退到本次升级前时，先暂停上游入队，确认所有邮件和回调的实际处理状态，备份当前数据并停止所有 Worker。核对上表中的损失，确认没有未完成回调后，使用**当前新版本**的代码和有效主密钥执行 `venv/bin/python -m alembic downgrade eb5ab6aa208d`。在独立目录恢复对应提交和依赖，确保 systemd 指向匹配的工作目录。若需还原第一次切换前的旧环境，先保存当前链接，再把该候选目录中保留的 `previous-venv` 放回原来的 `venv` 路径。已有多次切换时须检查链接最终指向。通过原版本的维护检查后启动并运行冒烟检查。若旧版本不兼容已产生的状态、迁移前版本不同或仍有回调待处理，应暂停该回退流程并核对副本。恢复旧数据库前还须对照 SMTP 与接收方日志处理新增、已发送和已通知的记录。

清理时保留当前 `venv`、回退环境以及它们引用的所有候选目录。过期归档和失败候选由运维人员根据磁盘空间与保留策略清理，避免删除有效符号链接指向的目录。

## 本机换钥和管理员恢复

- **轮换数据库加密密钥**。先停服并备份，确认原密钥可用。将新随机值写入 `.env` 的 `SECRET_KEY`，在项目根目录执行 `venv/bin/python -m app.maintenance rekey`，按终端提示输入旧密钥。工具在同一事务中检查并重新加密 SMTP 密码和项目管理密钥，校验管理密钥摘要。未迁移的旧版本只会处理 SMTP 密码。任意一条失败会回滚整批变更，此时也应恢复原配置。成功后执行 `venv/bin/python -m app.maintenance check`，妥善保留与旧备份匹配的原密钥。再执行剩余升级步骤并启动服务。
- **重置已有管理员密码**。在授权服务器终端执行 `venv/bin/python -m app.maintenance reset-admin admin`，最后的 `admin` 替换为实际用户名。命令只更新已有启用账号，改密后原会话失效。

## 队列和回调

`WORKER_CONCURRENCY` 默认为 5，`WORKER_POLL_INTERVAL` 默认为 1 秒，`SMTP_TIMEOUT` 默认为 45 秒且最多 180 秒。调低并发有助于降低同时连接数。每个 SMTP 的滚动小时和 24 小时限额包含已接受、部分接受、在途和窗口内待核实的任务。停用项目会暂停新领取，已经提交给 SMTP 的投递无法撤回。

Worker 约每 30 秒检查超过 5 分钟的领取记录。连接、认证、信封阶段及等待 DATA 的 354 许可时临时中断可以退避重试。同轮自动重试沿用首次预留时的通道，永久拒收的地址会跳过。获得 354 并落库后无法确认最终结果时标记 `uncertain`，请先按任务编号、实际 Message-ID、通道、时间和收件人核对服务商记录。已收到明确成功应答时先保存结果，退出超时只记录日志。明确的永久拒收终止本轮。部分拒收和全部拒收混有临时错误时，可仅补发 4xx 地址。存在投递中任务或待处理回调时不能硬删除项目。删除已预留的通道也会被拦截。先停用，再等待已领取的投递结束。

回调表 `webhook_events` 与任务结果同事务写入。两个后台协程领取到期事件，网络请求不占用数据库连接。单次 10 秒超时，处理租约 60 秒，暂时性错误最多追加 4 次尝试。事件处理结果和幂等映射随原任务保留。监控页面的实时计数只覆盖本次 SSE 连接，任务管理和数据库记录用于核查历史。回调不是必达通道，接收端需要去重并对账。详见 [API 回调说明](api.md#六webhook-回调)。

后台共享统计在单进程内缓存 5 秒，未按项目筛选的趋势快照缓存 15 秒。监控页每 10 秒更新队列及 Worker，每 60 秒更新趋势。项目 API 的统计按请求实时查询。
