# Mailpilot API 对接文档

## 概述

Mailpilot 是一个统一邮件发送服务，提供异步邮件队列、模板渲染、发送状态查询等能力。

- **Base URL**：`https://mail.example.com/api/v1`
- **认证方式**：除 `/health` 和 `/ready` 外，接口均需在请求头中携带 `X-API-Key`
- **数据格式**：请求与响应均为 `application/json`
- **发送模式**：异步队列。提交后立即返回 `task_id`，实际发送由后台 Worker 处理

---

## 认证

每个项目有独立的密钥。管理员可以在「项目管理」验证当前登录密码，按项目查看管理密钥。列表只显示摘要标识，管理密钥以密文保存。轮换后原值立即失效。

```
X-API-Key: your-api-key-here
```

每把密钥只对应一个项目。建议业务系统使用发信密钥，模板和 SMTP 管理由独立的管理方负责。

| 密钥 | 权限 |
|------|------|
| 发信密钥（`mp_send_` 前缀） | 提交直接或模板邮件、查询与管理本项目任务、读取统计 |
| 管理密钥（原 API Key） | 上述权限以及模板和 SMTP 配置管理 |

在「项目管理」中生成、重置或撤销发信密钥。明文仅在生成时显示一次。重置该类密钥会使上一把立即失效。停用项目会拒绝新请求并暂停领取排队任务，重新启用后继续处理。已交给 SMTP 的邮件无法撤回。

---

## 任务状态说明

| 状态 | 含义 |
|------|------|
| `pending` | 已入队，等待处理 |
| `processing` | Worker 正在处理 |
| `sent` | SMTP 已接受全部收件人，最终入箱仍取决于接收方 |
| `partial` | 部分收件人被拒收，详情见 `rejected_recipients` |
| `uncertain` | 投递结果不确定，需要核对 SMTP 日志，系统不会自动重发 |
| `failed` | 已终止投递，可能是永久拒收或重试耗尽 |
| `retry` | 等待重试或等待 SMTP 配额恢复 |
| `cancelled` | 已取消 |

---

## 一、发送邮件

两个发送接口都支持可选请求头 `Idempotency-Key`。同一笔业务的超时重试请复用原键和原内容，新业务请使用新键。

```http
Idempotency-Key: order-72403-shipping-notice
```

- 键须为 1 至 128 个可见 ASCII 字符，区分大小写，不允许空格和重复请求头。不提供时每次都创建独立任务。
- 同一项目的两个发送接口共用键空间。服务对校验后的请求字段和发送方式计算摘要。JSON 对象的键顺序与等价默认值不影响判断，数组顺序会影响判断。
- 同键同内容的并发或重复请求会得到同一个 `task_id` 和任务**当前**状态。重放不会重新渲染已修改或删除的模板。换内容或换发送方式会返回 409。
- 键与任务在同一事务中提交，只有成功创建任务才占用键。映射随任务保留，删除任务或项目时一并清除。取消、失败和手动重试不会释放该键。此机制覆盖入队去重，SMTP 结果待核实时仍需人工核实。


### 1.1 直接发送

**POST** `/send`

直接传入邮件内容。提交成功表示任务已创建，最终结果请查询任务。每项正文按 UTF-8 计最多 512,000 字节，主题不得含换行。未指定配置时，Worker 首次预留额度会选择当前启用的默认通道。同一轮的自动重试固定使用这个通道，停用或删除后不会自行切换。手动整封重试会为未指定通道的任务重新选择当前默认通道。显式指定的通道如被停用或删除，系统不会自动改走其他通道。定时发送时间必须包含时区。

**请求体**

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `to` | `string[]` | ✅ | 收件人列表，合法邮箱地址，1~50 个 |
| `subject` | `string` | ✅ | 邮件主题，最长 500 字符 |
| `body_html` | `string` | ⚠️ | HTML 正文（与 `body_text` 至少填一个），最大 512KB |
| `body_text` | `string` | ⚠️ | 纯文本正文，最大 512KB |
| `cc` | `string[]` | ❌ | 抄送列表，最多 50 个 |
| `bcc` | `string[]` | ❌ | 密送列表，最多 50 个 |
| `reply_to` | `string` | ❌ | 回复地址 |
| `priority` | `integer` | ❌ | 优先级，数字越大越优先，默认 `0`，范围 `0~100` |
| `max_retries` | `integer` | ❌ | 最大重试次数，默认 `3`，范围 `0~10` |
| `smtp_config` | `string` | ❌ | SMTP 配置的 UUID，不传则使用项目默认配置 |
| `webhook_url` | `string` | ❌ | 发送结果回调地址（必须为合法 HTTP/HTTPS URL），见「Webhook」章节 |
| `scheduled_at` | `string` | ❌ | 定时发送时间，ISO 8601 格式，如 `2026-03-01T09:00:00+08:00` |

**请求示例**

```json
{
  "to": ["user@example.com"],
  "cc": ["manager@example.com"],
  "subject": "您的订单已发货",
  "body_html": "<p>您好，您的订单 <b>#12345</b> 已发货。</p>",
  "body_text": "您好，您的订单 #12345 已发货。",
  "priority": 1,
  "webhook_url": "https://your-app.com/hooks/email-status"
}
```

**响应示例**

```json
{
  "task_id": "550e8400-e29b-41d4-a716-446655440000",
  "status": "pending"
}
```

---

### 1.2 模板发送

**POST** `/send/template`

使用已启用的模板。提交时完成校验和渲染，保存主题、HTML 和纯文本快照。后续更新、删除和同名重建模板不改变已入队内容。变量对象序列化后最多 128,000 字节，定时发送时间必须包含时区。

**请求体**

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `to` | `string[]` | ✅ | 收件人列表，1~50 个 |
| `template` | `string` | ✅ | 模板名称（在管理界面查看） |
| `variables` | `object` | ❌ | 模板变量键值对，默认 `{}` |
| `cc` | `string[]` | ❌ | 抄送列表，最多 50 个 |
| `bcc` | `string[]` | ❌ | 密送列表，最多 50 个 |
| `reply_to` | `string` | ❌ | 回复地址 |
| `priority` | `integer` | ❌ | 优先级，默认 `0`，范围 `0~100` |
| `max_retries` | `integer` | ❌ | 最大重试次数，默认 `3`，范围 `0~10` |
| `smtp_config` | `string` | ❌ | SMTP 配置 UUID，不传则使用项目默认 |
| `webhook_url` | `string` | ❌ | 回调地址（必须为合法 HTTP/HTTPS URL） |
| `scheduled_at` | `string` | ❌ | 定时发送时间（ISO 8601） |

**请求示例**

```json
{
  "to": ["newuser@example.com"],
  "template": "registration_pending",
  "variables": {
    "username": "张三",
    "email": "newuser@example.com",
    "support_email": "support@goodsmart.com"
  }
}
```

**响应示例**

```json
{
  "task_id": "550e8400-e29b-41d4-a716-446655440000",
  "status": "pending"
}
```

---

## 二、任务管理

### 2.1 查询任务详情

**GET** `/tasks/{task_id}`

**响应示例**

```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "project_id": "...",
  "to_addrs": ["user@example.com"],
  "cc_addrs": null,
  "bcc_addrs": null,
  "subject": "您的订单已发货",
  "status": "sent",
  "priority": 0,
  "delivery_round": 1,
  "retry_count": 0,
  "max_retries": 3,
  "error": null,
  "next_retry_at": null,
  "rejected_recipients": null,
  "retry_task_id": null,
  "created_at": "2026-02-24T10:00:00Z",
  "scheduled_at": null,
  "sent_at": "2026-02-24T10:00:03Z"
}
```

---

`rejected_recipients` 按地址记录 SMTP 拒收码和简短原因，例如 `{"later@example.com":{"code":450,"message":"try later"}}`。`partial` 中其余信封收件人已被 SMTP 接受。`sent_at` 表示全部或部分接受时间。`retry_count` 记录本轮失败次数，限流等待不增加该值。`max_retries` 是初次尝试后允许的自动重试次数。例如默认允许重试 3 次，耗尽时本轮可累计失败 4 次。`delivery_round` 表示投递轮次。收到 SMTP 的 354 许可之前临时断开可以重试。正文提交后未获得明确答复时标记 `uncertain`，不自动重试。同轮发生临时故障时已永久拒收的地址不会进入下一次自动尝试。

### 2.2 查询任务列表

**GET** `/tasks`

**查询参数**

| 参数 | 类型 | 说明 |
|------|------|------|
| `status` | `string` | 按状态筛选：`pending` / `processing` / `sent` / `failed` / `retry` / `cancelled` / `partial` / `uncertain` |
| `page` | `integer` | 页码，默认 `1`，最小 `1` |
| `page_size` | `integer` | 每页数量，默认 `20`，范围 `1~100` |

**请求示例**

```
GET /api/v1/tasks?status=failed&page=1&page_size=20
```

**响应示例**

```json
{
  "items": [...],
  "total": 42,
  "page": 1,
  "page_size": 20
}
```

---

### 2.3 取消任务

**POST** `/tasks/{task_id}/cancel`

只有 `pending` / `retry` 状态的任务可以取消。

**响应示例**

```json
{ "message": "已取消" }
```

---

### 2.4 手动重试

**POST** `/tasks/{task_id}/retry?expected_round=1`

请传入上次查询得到的 `delivery_round` 作为 `expected_round`。为兼容首次重试，省略参数等同于 1。轮次变化时返回 409，请重新查询，核实失败原因并由操作员确认后再发起下一轮。

将尚未创建补发任务的 `failed` 任务重新放入队列。原任务编号保持不变，轮次加一，失败次数清零。整封重试会包含所有地址，若存在永久拒收，请先确认原因已解决。已部分接收或待核实的任务禁止整封重试。

**响应示例**

```json
{ "message": "已重新加入队列" }
```

---

### 2.5 补发临时拒收地址

**POST** `/tasks/{task_id}/retry-rejected`

对 `partial` 或全部拒收的 `failed` 任务，只补发有明确 SMTP 4xx 记录的地址，保留原正文、配置、抄送和密送角色。返回 `{"task_id":"补发任务的 UUID"}`。重复请求返回同一编号，原任务保留原结果并通过 `retry_task_id` 关联补发任务。永久拒收地址和已接受地址不会收到补发。没有符合条件的地址时返回 400。补发任务沿用原回调地址，回调中使用新编号。

---

## 三、模板管理

模板在管理界面创建后，可通过 API 进行增删改查和预览。
**模板以 `name` 作为唯一标识**（同项目内唯一），发送时传 `template` 字段填写 name。

模板支持 JSON 字段、下标、条件判断和有界的 `for` 循环。单个模板最多 8 个循环，每个数组或对象不超过 256 项，不允许嵌套循环、递归、调用函数、导入模板或关闭转义。可用过滤器有 `default`、`d`、`upper`、`lower`、`trim`、`length`、`capitalize`、`title`、`e` 和 `escape`。HTML 插值自动转义，主题与纯文本按原文输出。模板名最多 100 个字符，不能含斜杠。语法、变量或渲染结果不符合限制时返回 422。

### 3.1 获取模板列表

**GET** `/templates`

**响应示例**

```json
[
  {
    "id": "...",
    "project_id": "...",
    "name": "registration_pending",
    "subject": "您的注册申请已收到",
    "body_html": "...",
    "body_text": "...",
    "variables": [],
    "description": "注册等待审批通知",
    "is_active": true,
    "created_at": "2026-02-24T10:00:00Z",
    "updated_at": null
  }
]
```

---

### 3.2 获取单个模板

**GET** `/templates/{name}`

---

### 3.3 创建模板

**POST** `/templates`

**请求体**

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `name` | `string` | ✅ | 模板名称，同项目唯一，建议蛇形命名如 `welcome_email` |
| `subject` | `string` | ✅ | 邮件主题，支持 Jinja2 变量，如 `欢迎 {{ username }}` |
| `body_html` | `string` | ✅ | HTML 正文，支持 Jinja2 |
| `body_text` | `string` | ❌ | 纯文本正文 |
| `variables` | `array` | ❌ | 变量描述（仅文档用途） |
| `description` | `string` | ❌ | 模板说明 |

**请求示例**

```json
{
  "name": "order_shipped",
  "subject": "您的订单 {{ order_id }} 已发货",
  "body_html": "<p>您好 {{ username }}，您的订单已发货，快递单号：{{ tracking_no }}</p>",
  "description": "订单发货通知"
}
```

**响应**：返回完整模板对象，HTTP 201。

---

### 3.4 更新模板

**PUT** `/templates/{name}`

只传需要修改的字段。`body_text`、`description`、`variables` 可传 `null` 清空。停用的模板可以用 `is_active: true` 重新启用。

**请求体（可选字段）**

| 字段 | 类型 | 说明 |
|------|------|------|
| `subject` | `string` | 新主题 |
| `body_html` | `string` | 新 HTML 正文 |
| `body_text` | `string` | 新纯文本正文 |
| `variables` | `array` | 变量描述 |
| `description` | `string` | 说明 |
| `is_active` | `boolean` | 是否启用 |

---

### 3.5 删除模板

**DELETE** `/templates/{name}`

**响应示例**

```json
{ "message": "已删除" }
```

---

### 3.6 预览模板渲染结果

**POST** `/templates/{name}/preview`

传入变量，返回渲染后的实际内容，用于调试。

**请求体**

```json
{
  "variables": {
    "username": "张三",
    "order_id": "#12345"
  }
}
```

**响应示例**

```json
{
  "subject": "您的订单 #12345 已发货",
  "body_html": "<p>您好 张三，您的订单已发货，快递单号：...</p>",
  "body_text": null
}
```

---

## 四、SMTP 配置管理

仅管理密钥可用。每个项目最多一个默认配置。只有启用的配置能设为默认。要停用当前默认项，请先选好替代项，或在同一请求中将 `is_default` 与 `is_active` 都设为 `false`。未指定通道且没有可用默认配置的任务将进入重试或失败。默认允许公网 SMTP 的加密传输，端口为 25、465、587 或 2525。特殊目标必须由服务运维人员显式许可。限额按每个配置的滚动 1 小时和 24 小时计算，包含已接受、部分接受、在途预留和窗口内结果不明的任务。每次提交按邮件计数。

### 4.1 获取 SMTP 配置列表

**GET** `/config/smtp`

**响应示例**

```json
[
  {
    "id": "...",
    "project_id": "...",
    "name": "主发送",
    "revision": 1,
    "host": "smtp.example.com",
    "port": 587,
    "username": "sender@example.com",
    "use_tls": true,
    "use_ssl": false,
    "from_email": "sender@example.com",
    "from_name": "系统通知",
    "max_per_hour": 100,
    "max_per_day": null,
    "is_default": true,
    "is_active": true,
    "created_at": "2026-02-24T10:00:00Z"
  }
]
```

---

### 4.2 创建 SMTP 配置

**POST** `/config/smtp`

**请求体**

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `host` | `string` | ✅ | SMTP 服务器地址 |
| `port` | `integer` | ❌ | 端口号，默认 `587` |
| `username` | `string` | ✅ | SMTP 用户名 |
| `password` | `string` | ✅ | SMTP 密码 |
| `from_email` | `string` | ✅ | 发件人邮箱。使用非 ASCII 信封地址时需确保通道支持 `SMTPUTF8`，否则本轮失败 |
| `name` | `string` | ❌ | 配置名称 |
| `use_tls` | `boolean` | ❌ | 使用 STARTTLS，默认 `true` |
| `use_ssl` | `boolean` | ❌ | 使用隐式 TLS，默认 `false`，开启时优先于 STARTTLS |
| `from_name` | `string` | ❌ | 发件人显示名称 |
| `max_per_hour` | `integer` | ❌ | 每小时最大发送数，默认 `100` |
| `max_per_day` | `integer` | ❌ | 每天最大发送数（按滚动 24 小时计），默认 `null`；`null` / `0` 表示不限 |
| `is_default` | `boolean` | ❌ | 是否为默认配置，默认 `false` |
| `is_active` | `boolean` | ❌ | 是否启用，默认 `true` |

---

### 4.3 更新 SMTP 配置

**PUT** `/config/smtp/{config_id}`

只传需要修改的字段。多端编辑时建议加上查询参数 `?expected_revision=1`，值取自上一次查询的 `revision`。通道被修改或失去默认状态后版本号会改变，使用旧版本号更新将返回 409。省略参数时保留原有更新方式。更改主机、端口、用户名或传输模式时必须重新提供非空密码。响应不包含密码。`name` 和 `from_name` 可传 `null` 清空。`max_per_day` 显式传 `null` 或 `0` 表示改为不限。

---

### 4.4 测试 SMTP 连接

**POST** `/config/smtp/{config_id}/test`

验证 SMTP 配置是否可以正常连接。

**响应示例**

```json
{
  "success": true,
  "message": "SMTP 连接测试成功"
}
```

---

## 五、统计与健康

### 5.1 发送统计

**GET** `/stats`

按数据库时区返回今日、本周和本月统计。`total`、`success`、`failed`、`partial` 和 `uncertain` 以创建时间分组，反映任务当前状态。`sent_in_period` 以 `sent_at` 计算本期被 SMTP 全部接受的任务数，含此前创建的任务。

**响应示例**

```json
{
  "today": { "total": 120, "success": 118, "failed": 2, "partial": 0, "uncertain": 0, "sent_in_period": 118 },
  "week":  { "total": 850, "success": 840, "failed": 10, "partial": 0, "uncertain": 0, "sent_in_period": 840 },
  "month": { "total": 3200, "success": 3180, "failed": 20, "partial": 0, "uncertain": 0, "sent_in_period": 3180 }
}
```

---

### 5.2 健康检查

**GET** `/health`

无需认证。用于监控系统存活探针。

**响应示例**

```json
{ "status": "ok" }
```

---

### 5.3 就绪检查

**GET** `/ready`

无需认证。数据库可查询、Worker 正在运行且近期成功轮询时返回 200 和 `{"status":"ok"}`，否则返回 503。回调调度器尚未完成首次扫描、或最近 30 秒内未成功扫描，也会返回 503。外部目标返回 HTTP 错误只反映在回调记录中。此检查不连接 SMTP。

---

## 六、Webhook 回调

发送时可传入 `webhook_url`。Worker 把最终结果和待通知事件写入同一数据库事务，再异步发出 HTTP POST。回调失败不会重发邮件。接收方应能处理重复、乱序和最终未送达三种情况。

### 触发时机

| 结果 | 业务处理 |
| --- | --- |
| `sent` | SMTP 已接受全部收件人。最终入箱仍取决于接收方。 |
| `partial` | 从任务详情读取拒收明细。只向需要补发的地址发送。 |
| `uncertain` | 核对服务商投递记录。包含新版本在领取超时恢复时判定的待核实结果。 |
| `failed` | 永久拒收或自动重试耗尽。人工重试后可能有下一轮结果。 |

排队、等待重试、取消均不生成事件。升级时不会为已有历史结果补建回调。

### 回调请求格式

请求类型为 `application/json`。同一任务的第一轮失败和人工重试后的第二轮成功会产生两个独立事件。

```json
{
  "event_id": "135b23ce-7270-4a43-b93c-23e62d61547d",
  "task_id": "550e8400-e29b-41d4-a716-446655440000",
  "delivery_round": 1,
  "status": "failed",
  "error": "SMTP 返回 554（SMTPDataError）"
}
```

```json
{
  "event_id": "49737c0e-75fe-4f9f-bfa8-5661b8d6d478",
  "task_id": "550e8400-e29b-41d4-a716-446655440000",
  "delivery_round": 2,
  "status": "sent",
  "error": null
}
```

| 字段 | 含义 |
| --- | --- |
| `event_id` | 单个结果事件的 UUID。回调重发时保持不变，用于去重。 |
| `task_id` | 原任务 UUID。按拒收地址补发会创建新任务。 |
| `delivery_round` | 从 1 递增的整数。人工整封重试开启下一轮，自动退避重试仍属同一轮。 |
| `status` | 该轮最终的投递状态。 |
| `error` | 失败、拒收或待核实的原因。全部接受时为 `null`。 |

### 投递和重试

- URL 最多 500 个字符，仅允许公网 HTTP(S) 地址，不能包含用户信息或片段。建议使用 HTTPS。服务每次都校验解析结果，不跟随重定向。
- 单次请求总超时 10 秒，收到任意 2xx 即完成。网络异常、超时、408、425、429 和 5xx 可再试 4 次，间隔依次为 30 秒、2 分钟、10 分钟、1 小时。其他 HTTP 响应和不允许的目标会终止该事件。
- 服务重启后会继续处理数据库中的待发送事件。处理进程意外退出时，已领取事件在 60 秒租约过期后可再次领取。每次领取都占用一次尝试，最多 5 次。第 5 次结果未写回时，租约到期后停止并提示核对接收端记录。回调可能已被对端接收，重复请求仍用原 `event_id`。
- 在管理端「任务管理」筛选“回调待处理”或“回调最终失败”。详情按每页 20 轮显示事件编号、尝试次数、错误和下次执行时间，可加载更早记录。首页按回调事件和涉及的任务分别计数。投递结果以 `GET /tasks/{task_id}` 回查为准，重要业务应定期对账。

### 接收端示例

回调可能先于发送接口的 HTTP 响应到达。发送前先生成随机的业务关联编号（例如 UUIDv4）并在本地保存发送意图。把编号放入自己的回调路径，例如 `https://hooks.example.com/hooks/email-status/{ref}`。收到发送响应后，在事务中把该编号与返回的任务号绑定。如果响应丢失，用原幂等键和相同内容取回任务号。

回调没有附带签名，关联编号只能用于查找本地记录。对已登记、短时间内等待绑定的任务返回 503，让服务稍后重试。对于新建的临时拒收补发任务，可回查原任务的 `retry_task_id` 后补充绑定。未知关联以及确认不匹配的任务返回 404。不要信任回调正文中的业务信息。以下 FastAPI 示例将业务存储留给接入方实现。

```python
from uuid import UUID

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI()


class Event(BaseModel):
    event_id: UUID
    task_id: UUID
    delivery_round: int = Field(ge=1)


@app.post("/hooks/email-status/{ref}")
async def receive(ref: UUID, event: Event):
    # 发送前已在业务库中登记 ref。配置从本地读取。
    intent = await lookup_intent(ref)
    if not intent:
        raise HTTPException(404, "未知关联")
    if not await matches_registered_task(intent, event.task_id):
        if intent.awaiting_binding:  # 有限等待，例如登记后的 5 分钟内
            raise HTTPException(503, "正在绑定任务号")
        raise HTTPException(404, "任务不匹配")
    project = intent.project
    try:
        async with httpx.AsyncClient(timeout=4) as client:
            result = await client.get(
                f"{project.api_base}/tasks/{event.task_id}",
                headers={"X-API-Key": project.sender_key},
            )
            result.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(503, "暂时无法核对任务")
    task = result.json()
    if event.delivery_round == task["delivery_round"] and task["status"] in {
        "sent", "partial", "uncertain", "failed"
    }:
        # 同一事务按 event_id 去重，并仅允许更高轮次覆盖已有结果。
        await store_result_once(event.event_id, task)
    return {"ok": True}
```

在 `store_result_once` 中为事件编号建立唯一约束，并对本地任务按轮次做条件更新。业务处理与事件记录一并提交后再返回 2xx。重复事件和过期轮次可以直接返回 2xx。若历史接收端只按 `task_id` 去重，升级前请改为回查当前结果并更新。

---

## 七、错误响应

错误响应含 `detail`。字段校验错误会返回含 `loc`、`msg` 和 `type` 的列表，其他业务错误使用字符串。

```json
{
  "detail": "错误描述"
}
```

| HTTP 状态码 | 含义 |
|------------|------|
| `400` | 请求参数错误（如 smtp_config 不是有效 UUID） |
| `401` | API Key 无效或缺失 |
| `403` | 发信密钥不能管理模板或 SMTP |
| `409` | 同一幂等键对应不同内容、唯一约束冲突或关联记录已变化 |
| `503` | 依赖或 Worker 暂未就绪 |
| `404` | 资源不存在（模板、任务） |
| `422` | 请求体格式错误（字段类型不匹配等） |
| `500` | 服务器内部错误 |

---

## 八、完整调用示例

### Python

```python
import httpx

BASE_URL = "https://mail.example.com/api/v1"
API_KEY  = "your-api-key-here"

headers = {"X-API-Key": API_KEY}

# 模板发送
resp = httpx.post(
    f"{BASE_URL}/send/template",
    headers={**headers, "Idempotency-Key": "registration-72403-pending"},
    json={
        "to": ["user@example.com"],
        "template": "registration_pending",
        "variables": {
            "username": "张三",
            "email": "user@example.com",
            "support_email": "support@goodsmart.com",
        },
    },
)
resp.raise_for_status()
task_id = resp.json()["task_id"]

# 查询结果
result = httpx.get(f"{BASE_URL}/tasks/{task_id}", headers=headers)
print(result.json()["status"])  # sent / failed / pending ...
```

### JavaScript / Node.js

```js
const BASE_URL = 'https://mail.example.com/api/v1';
const API_KEY  = 'your-api-key-here';

const headers = {
  'X-API-Key': API_KEY,
  'Content-Type': 'application/json',
};

// 模板发送
const resp = await fetch(`${BASE_URL}/send/template`, {
  method: 'POST',
  headers,
  body: JSON.stringify({
    to: ['user@example.com'],
    template: 'registration_pending',
    variables: {
      username: '张三',
      email: 'user@example.com',
      support_email: 'support@goodsmart.com',
    },
  }),
});
const { task_id } = await resp.json();

// 查询状态
const status = await fetch(`${BASE_URL}/tasks/${task_id}`, { headers });
console.log(await status.json());
```

### curl

```bash
# 模板发送
curl -X POST https://mail.example.com/api/v1/send/template \
  -H "X-API-Key: your-api-key-here" \
  -H "Content-Type: application/json" \
  -d '{
    "to": ["user@example.com"],
    "template": "registration_pending",
    "variables": {
      "username": "张三",
      "email": "user@example.com",
      "support_email": "support@goodsmart.com"
    }
  }'

# 查询任务状态
curl https://mail.example.com/api/v1/tasks/{task_id} \
  -H "X-API-Key: your-api-key-here"
```

---

