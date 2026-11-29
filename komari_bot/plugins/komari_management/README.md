# Komari Management 前端对接说明

> 最后同步：2026-11-29。本文以当前后端代码与 OpenAPI Schema 为准，面向管理后台前端开发。

Komari Management 统一把配置、提示词、维护公告以及各业务插件的管理 API 挂载到 NoneBot2 的 FastAPI 应用。前端不需要对接独立的管理服务，所有接口共用同一后端 Origin、Bearer 鉴权和 CORS 配置。

## 1. 联调入口

- Swagger UI：由 `FASTAPI_DOCS_URL` 配置，项目建议值为 `/api/docs`
- OpenAPI JSON：由 `FASTAPI_OPENAPI_URL` 配置，项目建议值为 `/api/openapi.json`
- API Base URL：使用机器人后端的 HTTP Origin，例如 `https://bot.example.com`

当前接口版本为 v2.0，所有业务路由统一使用 `/api/v2/<plugin>`。这是破坏性升级，旧版路由与兼容入口均不再注册，前端必须一次性更新 Base URL。

Swagger/OpenAPI 文档本身可以公开访问，但下列业务接口全部需要 Bearer Token。

### 管理 API 启动配置

管理插件自身的全部配置只从 NoneBot dotenv／进程环境变量读取。
管理插件不再读取 PostgreSQL 中的自身配置。
所有变量使用 `KOMARI_MANAGEMENT_` 前缀。
进程环境变量覆盖同名 dotenv 值。
修改任意自身配置后必须重启后端。
其他插件仍通过管理 API 读写 PostgreSQL 动态配置。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `KOMARI_MANAGEMENT_API_ENABLED` | `false` | 启用管理 API |
| `KOMARI_MANAGEMENT_API_CREDENTIALS` | `[]` | 具名凭据 JSON 数组 |
| `KOMARI_MANAGEMENT_API_ALLOWED_ORIGINS` | `[]` | 前端 Origin JSON 数组 |
| `KOMARI_MANAGEMENT_ANNOUNCE_STATUS_PAGE_URL` | `https://your.status.page/url/here` | 维护通知状态页 |
| `KOMARI_MANAGEMENT_ANNOUNCE_MAX_GROUP_COUNT` | `20` | 单次通知群数上限 |
| `KOMARI_MANAGEMENT_ANNOUNCE_SEND_INTERVAL_SECONDS` | `1.0` | 逐群发送间隔秒数 |
| `KOMARI_MANAGEMENT_ANNOUNCE_REQUEST_COOLDOWN_SECONDS` | `30.0` | 通知请求冷却秒数 |

后端注册管理 API 需要满足 3 个条件：

- `KOMARI_MANAGEMENT_API_ENABLED=true`。
- `KOMARI_MANAGEMENT_API_CREDENTIALS` 至少包含 1 条格式有效的凭据。
- NoneBot2 使用 FastAPI Driver。

凭据必须尚未到达 `revoked_at`，才能通过请求鉴权。
浏览器跨域访问还需要配置 `KOMARI_MANAGEMENT_API_ALLOWED_ORIGINS`。
Origin 必须匹配协议、主机和端口。
CORS 不替代 Bearer 鉴权。

### 首次配置

警告：Token 是秘密值，禁止提交包含真实凭据的环境文件。

1. 生成随机 Token：`python -c "import secrets; print(secrets.token_urlsafe(32))"`。预期输出随机字符串，检查输出长度不小于 16 个字符。
2. 写入部署使用的私有 dotenv 文件。按下例替换 Token 与前端地址，检查凭据值是 JSON 数组。

   ```dotenv
   KOMARI_MANAGEMENT_API_ENABLED=true
   KOMARI_MANAGEMENT_API_CREDENTIALS='[{"credential_id":"dashboard","token":"<random-token>","permissions":["*"],"revoked_at":null}]'
   KOMARI_MANAGEMENT_API_ALLOWED_ORIGINS=["https://admin.example.com"]
   ```

3. 重启后端。预期管理 API 注册成功，检查日志出现“管理 API 已注册”。
4. 使用 Token 请求 `GET /api/v2/komari-management-config/resources`。预期返回 `200`，检查列表中存在其他插件配置且没有 `komari_management`。

### 存量部署升级

启用开关只读取 `KOMARI_MANAGEMENT_API_ENABLED`。
旧环境变量名不再生效。
操作者必须在私有环境配置中完成改名。
代码不自动修改真实环境文件。

警告：迁移 `0034` 永久删除 `komari_management_config`。
容器 prestart 会自动执行迁移。
升级前必须在私有部署配置中准备全部 `KOMARI_MANAGEMENT_*` 值。
迁移不导出凭据，也不写入 dotenv。
升级后不提供数据库配置回退。
公告业务表继续保留。
生产凭据转移、迁移与重启需要单独授权。

## 2. 公共请求约定

### 2.1 鉴权

每个请求都应发送：

```http
Authorization: Bearer <management-token>
```

前端不得把 Token 写入 URL、日志、错误上报、Local Storage 明文快照或页面可序列化状态。是否采用仅内存存储或安全代理层，由前端部署方式决定。

鉴权错误：

- `401`：没有 Token、Token 错误或凭据已到撤销时间；
- `403`：Token 有效，但没有当前接口所需权限。

具名凭据支持精确权限、资源通配符（例如 `config:*`）和全局通配符 `*`。写权限自动包含同资源的读权限；`announce:send` 自动包含 `announce:read`，`reply_fulfillment:manage` 自动包含 `reply_fulfillment:read`。

`KOMARI_MANAGEMENT_API_CREDENTIALS` 接受下列 JSON 数组结构：

```json
[
  {
    "credential_id": "management-dashboard",
    "token": "<random-token>",
    "permissions": ["config:read", "config:write"],
    "revoked_at": null
  }
]
```

`<random-token>` 是占位符，必须替换为生成的随机 Token。
Token 必须为 16 至 512 个无空格可打印 ASCII 字符。
Token 至少包含 8 种不同字符。
数组最多包含 32 条凭据。
凭据标识与 Token 分别保持唯一。
`revoked_at` 非空时必须包含时区。
轮换 Token 或修改权限后必须重启后端。
已加载的 `revoked_at` 到期后自动拒绝请求，无需重启。
旧单 Token 配置不生效。
已退役的日志权限不再授予能力。

| 功能 | 读权限 | 写权限 |
| --- | --- | --- |
| 动态配置 | `config:read` | `config:write` |
| 提示词 | `prompt:read` | `prompt:write` |
| 维护公告 | `announce:read` | `announce:send` |
| 知识库 | `knowledge:read` | `knowledge:write` |
| 帮助库 | `help:read` | `help:write` |
| 记忆库 | `memory:read` | `memory:write` |
| 搜索提供者描述 | `search:read` | 无写接口 |
| 用户封禁 | `user_ban:read` | `user_ban:write` |
| 回复履约对账 | `reply_fulfillment:read` | `reply_fulfillment:manage` |

### 2.2 审计写请求头

以下写接口必须发送非空的变更原因：

```http
X-Komari-Change-Reason: update-sentry-pii-setting
```

变更原因必须是不超过 200 字的可打印文本。缺失或空值会返回：

```json
{
  "detail": "写操作必须提供 X-Komari-Change-Reason"
}
```

对应状态码为 `400`。当前需要该请求头的接口是：

- 配置：字段更新（必须携带 `If-Match: "<revision>"`）、资源重载（无需 `If-Match`）；
- 提示词：整份替换、单字段更新；
- 维护公告：发送；
- 用户封禁：封禁、解封；
- 回复履约对账：确认送达、确认未送达、承诺续跑。

这些接口还接受：

```http
X-Request-ID: web-019f7909-201b-7002
```

调用方不传时后端会生成，但前端应主动生成并记录。格式为 1～64 个字符，首字符必须是字母或数字，后续只允许字母、数字、`_`、`.`、`:`、`-`。

回复履约对账的写接口例外：`X-Request-ID` 是必填请求头，缺失返回 `400`，格式非法返回 `422`，后端不会自动生成——每个处置动作都必须绑定调用方显式分配的审计链路 ID。

维护公告使用 `X-Request-ID` 作为持久化幂等键。重试同一次发送必须复用原 ID 和完全相同的请求体；新公告必须生成新 ID，不能让同一个 ID 对应不同内容。

### 2.3 推荐请求封装

```ts
type AuditHeadersOptions = {
  reason: string;
  requestId: string;
};

export function managementHeaders(
  token: string,
  audit?: AuditHeadersOptions,
): HeadersInit {
  return {
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json",
    ...(audit
      ? {
          "X-Komari-Change-Reason": audit.reason,
          "X-Request-ID": audit.requestId,
        }
      : {}),
  };
}
```

前端应使用 JSON 原生类型传值，例如布尔字段发送 `true`，不要发送字符串 `"true"`。`DELETE` 返回 `204` 时不要继续解析 JSON。

### 2.4 错误响应

常规错误结构为：

```ts
type ApiError = {
  detail: string | Record<string, unknown> | Array<Record<string, unknown>>;
};
```

`detail` 不能只按字符串处理：FastAPI 参数校验和部分业务错误会返回对象或数组。例如维护公告冷却时返回：

```json
{
  "detail": {
    "message": "维护通知发送过于频繁，请稍后再试",
    "remaining_seconds": 12.5
  }
}
```

建议统一处理以下状态码：

| 状态码 | 前端行为 |
| --- | --- |
| `400` | 展示请求条件错误；优先检查 `X-Komari-Change-Reason` |
| `401` | 清除当前管理凭据并回到登录页 |
| `403` | 展示权限不足，不要按登录失效处理 |
| `404` | 刷新列表，目标可能已不存在 |
| `409` | 处理并发更新、修订冲突、幂等冲突或正在执行状态 |
| `422` | 展示字段校验信息或修复请求格式 / 非法 `If-Match` |
| `428` | 缺少必填 `If-Match` 请求头；刷新详情获取当前修订后重试 |
| `429` | 按 `remaining_seconds` 禁用提交按钮 |
| `503` | 服务依赖未就绪，可保留页面并允许稍后重试 |

## 3. 动态配置页面

Base path：`/api/v2/komari-management-config`

| 方法 | 路径 | 权限 | 用途 |
| --- | --- | --- | --- |
| `GET` | `/resources` | `config:read` | 静态获取资源摘要及字段/分区元数据（不读库，不含 `revision`） |
| `GET` | `/resources/{resource_id}` | `config:read` | 直读 PostgreSQL 获取配置值、生效状态、`revision`、`updated_at` 与 `ETag` |
| `PATCH` | `/resources/{resource_id}/fields/{field_name}` | `config:write` | 基于强 `If-Match` 单事务原子更新单个字段 |
| `POST` | `/resources/{resource_id}/reload` | `config:write` | 从 PostgreSQL 重载资源（无需 `If-Match`，返回最新 `revision` 与 `ETag`） |

管理插件自身不在资源列表中。
访问 `/resources/komari_management` 返回 `404`（`resource_not_found`）。

当前资源 ID：

```text
komari_context
komari_memory
komari_chat
komari_knowledge
komari_help
embedding_provider
group_history_summary
komari_decision
komari_sentry
sr
komari_roulette
user_data
komari_search
komari_custom
```

### 版本契约与并发控制（ADR-0019 / TSK-211）

- **列表摘要（`GET /resources`）**：纯静态读取已注册 Schema 元数据，不访问数据库、不返回 `revision` 或 `updated_at`，单个资源存储故障不影响目录加载。
- **详情与 `ETag`**：`GET /resources/{resource_id}` 绕过 1 秒进程内缓存直接读取 PostgreSQL（空表首次读取自动初始化 `revision = 1`；库不可达或数据损坏直接返回 `503 storage_unavailable`，不退回内存缓存）。`ConfigResourceDetail` 必填字段包含 `revision`（正整数，按 `resource_id` 独立递增）与 `updated_at`（UTC RFC 3339），且响应头携带强 `ETag: "<revision>"`（CORS 已通过 `Access-Control-Expose-Headers: ETag` 暴露）。
- **条件更新（`PATCH /resources/{resource_id}/fields/{field_name}`）**：
  - 必须携带强 `If-Match: "<revision>"`（去除首尾空白后匹配 `^"[1-9][0-9]*"$`；拒绝空串、`*`、`W/"..."`、无引号数字、`"0"`、前导零与多值）；缺失返回 `428 precondition_required`，格式非法返回 `422 invalid_if_match`。
  - 服务端在单个 PostgreSQL 事务内对单行加锁核对 `expected_revision`：行不存在或修订不匹配返回 `409 revision_conflict`（不基于新版兄弟字段误报 `422`）；校验通过后写入并使 `revision` 加 `1`（同值与同秘密字段写入同样递增，防止秘密值相等性探测侧信道）。
  - 成功固定返回 `200`、本次事务实际提交快照对应的 `ConfigResourceDetail` 与响应头 `ETag: "<revision>"`（绝不混入同时发生的更高并发修订）。同一资源多字段连续保存时，前端应依次用上一次成功响应的 `revision`（或 `ETag`）推进下一个 `If-Match`。
- **生效状态表达**：对于 `apply_mode="immediate"` 的字段，仅当当前进程内存缓存修订已追上本次提交修订时，`effective_value` 才填充脱敏后的保存值；若已落库但本地缓存尚未追上，则 `effective_value` 为 `null`（表示生效状态未知）。`rebuild` 与 `restart` 字段保持 `effective_value = null`。
- **运维重载（`POST /resources/{resource_id}/reload`）**：无需 `If-Match`，需 `config:write` 与 `X-Komari-Change-Reason`，重载成功返回最新 `ConfigResourceDetail` 与 `ETag`。

字段更新请求体只有一层 `value`（禁止额外字段）：

```json
{
  "value": true
}
```

例如更新 `komari_sentry.send_default_pii`：

```http
PATCH /api/v2/komari-management-config/resources/komari_sentry/fields/send_default_pii
Authorization: Bearer <management-token>
Content-Type: application/json
If-Match: "1"
X-Komari-Change-Reason: update-sentry-pii-setting
X-Request-ID: config-komari-sentry-pii-001

{"value":true}
```

### 封闭错误模型与零回显

除鉴权 `401`/`403` 与缺失 `X-Komari-Change-Reason` 的 `400` 外，本路由错误响应统一为 `{"detail": {"code": "<ConfigErrorCode>", "message": "<安全文本>"}}`，且全链路禁止回显原始请求输入或秘密值：

| `detail.code` | HTTP 状态码 | 说明 |
| --- | --- | --- |
| `resource_not_found` | `404` | 未找到指定 `resource_id` |
| `precondition_required` | `428` | `PATCH` 缺少 `If-Match` 请求头 |
| `invalid_if_match` | `422` | `If-Match` 不满足正整数强 ETag 语法 |
| `revision_conflict` | `409` | 数据库无记录或 `revision` 与 `If-Match` 不一致 |
| `unknown_field` | `422` | 目标资源不存在指定公开 `field_name` |
| `invalid_request` | `422` | JSON 解析失败、缺 `value`、含额外键，或审计头格式非法 |
| `invalid_field_value` | `422` | 字段约束或跨字段模型校验失败（仅安全路径与规则提示） |
| `storage_unavailable` | `503` | 存储不可达或持久化记录损坏 |
| `internal_error` | `500` | 未分类内部异常 |

`send_default_pii` 默认关闭且重启后生效。该开关仅控制是否向 Sentry 上报
user 上下文（用户标识）；其余诊断数据（异常正文、breadcrumb、Sentry Logs
正文、事务/span、堆栈局部变量等）默认全量上报，只通过黑名单式脱敏隐藏
凭据类字段（API Key、Token、密码、连接串、DSN、API 形状 URL 等）。
已经发送的历史事件不会补发或恢复。

资源列表与详情响应中的关键字段：

```ts
type ConfigSectionDescriptor = {
  section_id: string;
  display_name: string;
  order: number;
};

type ConfigFieldMetadata = {
  secret: boolean;
  apply_mode: "immediate" | "rebuild" | "restart";
  section_id: string | null;
};

type ConfigFieldState = {
  secret: boolean;
  apply_mode: "immediate" | "rebuild" | "restart";
  configured_value: unknown;
  effective_value: unknown;
  source: string;
  effective_source:
    | "dynamic_config"
    | "service_snapshot"
    | "process_startup_snapshot";
  restart_required: boolean;
};

// 资源级分区元数据：资源摘要（GET /resources 的 items[]）与
// 资源详情（GET /resources/{resource_id}）都包含这一形状。
type ConfigResourceMetadata = {
  sections: ConfigSectionDescriptor[];
  field_metadata: Record<string, ConfigFieldMetadata>;
};
```

`GET /resources` 的资源摘要与 `GET /resources/{resource_id}` 的详情都返回 `sections` 与 `field_metadata`。`sections` 是后端按 `(order, section_id)` 确定性排序后的分区描述符数组，`field_metadata[field_name].section_id` 是字段归属分区的唯一权威引用。

分区渲染规则：

- 表单按 `sections` 的数组顺序渲染分区标题与字段分组，不要按 `display_name` 重新排序，也不要假定分区声明顺序就是展示顺序；
- 字段归属只看 `field_metadata[field_name].section_id`：前端不得根据字段名前缀（如 `tavily_`、`exa_`）猜测分区，也不得硬编码字段清单。Schema 新增字段会随接口自动出现在 `field_metadata` 中，并归入其 `section_id` 指向的分区；
- `section_id=null` 表示该字段未分区：统一渲染在全部已声明分区之后的“未分区”区域；未声明 `sections` 的资源（`sections: []`）所有字段都是 `null`，此时直接渲染平铺表单；
- `sections` 只包含布局元数据（`section_id` / `display_name` / `order`），不含 `values`、`configured_value`、`effective_value`、默认值或任何秘密掩码。配置值只能从详情的 `values` 与 `field_states` 读取，禁止把 `sections` 当作值读取旁路，也不要假设分区元数据会暴露被掩码的秘密字段内容；
- `ConfigFieldState` 是有意独立于 `ConfigFieldMetadata` 的扁平类型，不包含 `section_id`：布局信息只存在于资源级 `sections` 与 `field_metadata[field_name].section_id`，前端不要试图从 `field_states` 取分区。

字段渲染规则（`secret`、`apply_mode`、`field_states`、`restart_required` 与掩码语义保持不变）：

- 使用 `field_descriptions` 作为字段说明，使用 `field_metadata` 和 `field_states` 展示生效方式；
- `apply_mode=immediate` 表示动态热更新字段；通常成功后即时生效，若返回中 `effective_value` 为 `null`，说明新修订已落库但当前进程运行态尚未追上，前端应提示“已保存，生效状态未确认”；
- `apply_mode=rebuild` 表示需要相关服务重建，`effective_value` 可能为 `null`；
- `apply_mode=restart` 表示必须重启进程，`restart_required=true`；
- `secret=true` 的值始终返回 `"******"`，包括 `values`、`configured_value` 和可展示的 `effective_value`；
- 不得把 `"******"` 当成真实值回写。秘密字段应使用空白密码框，仅在用户明确输入新值时提交；
- 管理凭据不属于动态配置资源。前端禁止通过配置 API 读取或编辑启动凭据。

## 4. Prompt 编辑页面

Base path：`/api/v2/komari-management-prompt`

| 方法 | 路径 | 权限 | 用途 |
| --- | --- | --- | --- |
| `GET` | `/resources` | `prompt:read` | 获取 Prompt 资源列表 |
| `GET` | `/resources/{resource_id}` | `prompt:read` | 获取字段值和 revision |
| `PUT` | `/resources/{resource_id}` | `prompt:write` | 整份替换 Prompt 字段对象 |
| `PATCH` | `/resources/{resource_id}/fields/{field_name}` | `prompt:write` | 更新单个 Prompt 字段 |

管理插件自身不在资源列表中。
访问 `/resources/komari_management` 返回 `404`。

当前资源 ID：

```text
komari_decision
```

聊天与群总结提示词使用 `/api/v2/komari-agent/prompts/{kind}`。
DSH 保存字面文本，Python 不保存第二份生效文案。

所有 Prompt 写操作除审计请求头外，还必须发送当前详情响应里的 `revision`：

```http
If-Match: "7"
```

这里只接受强 ETag；`W/"7"` 会返回 `422`。后端目前通过响应 JSON 的 `revision` 字段返回版本号，不依赖响应 `ETag` 头。

单字段更新：

```json
{
  "value": "新的 Prompt 内容"
}
```

整份替换直接发送字段对象，不要包在 `values` 中：

```json
{
  "system_prompt": "……",
  "memory_ack": "……",
  "memory_ack_role": "assistant",
  "output_instruction": "……",
  "cot_prefix": "……",
  "cot_prefix_role": "assistant"
}
```

`PUT` 会把没有提交的字段恢复为该资源的代码默认值，因此前端执行整份替换时应提交当前详情的完整 `values`，再覆盖用户修改的字段。

收到 `409` 表示 revision 已过期。前端应重新 GET 最新详情，保留用户草稿并提示比较差异，不能静默覆盖。

## 5. 维护公告页面

Base path：`/api/v2/komari-announce`

| 方法 | 路径 | 权限 | 用途 |
| --- | --- | --- | --- |
| `GET` | `/groups` | `announce:read` | 获取所有在线 Bot 可见的群 |
| `POST` | `/maintenance` | `announce:send` | 向选中的群发送维护公告 |

群列表会合并多个 Bot 的结果。`bot_ids` 表示可以访问该群的 Bot，`unavailable_bot_count` 表示拉取群列表失败的 Bot 数量。

发送请求：

```json
{
  "title": "数据库维护",
  "content": "升级 PostgreSQL\n重建向量索引",
  "scheduled_time": "2026-07-20 02:00-03:00 CST",
  "group_ids": [10001, 10002]
}
```

对接注意事项：

- 必须携带 `X-Komari-Change-Reason`；
- 必须由前端稳定生成 `X-Request-ID`，提交后在请求完成前禁止重复点击；
- 网络错误重试时复用相同 ID 和请求体，后端会返回已保存的结果或明确的冲突状态；
- `results[].status` 为 `success`、`unreachable` 或 `failed`，HTTP `200` 不代表所有群都发送成功；
- 遇到 `error_code=delivery_unknown` 时展示“需要人工核对”，禁止前端自动换新 request ID 重发；
- 单次群数量还受动态配置 `announce_max_group_count` 限制。

## 6. 用户封禁页面

Base path：`/api/v2/komari-user-bans`

| 方法 | 路径 | 权限 | 用途 |
| --- | --- | --- | --- |
| `GET` | `/bans?scope=all&page=1&page_size=20` | `user_ban:read` | 分页查询有效封禁 |
| `GET` | `/bans/{user_id}` | `user_ban:read` | 查询一个 QQ 用户 |
| `POST` | `/bans` | `user_ban:write` | 创建或覆盖封禁 |
| `DELETE` | `/bans/{user_id}/{scope}` | `user_ban:write` | 解除指定作用域封禁 |

封禁请求：

```json
{
  "user_id": "10086",
  "scope": "all",
  "duration": "7d",
  "reason": "违规操作"
}
```

- `user_id` 必须是无前导零的正整数字符串，不能作为 JSON number 发送；
- `scope` 可为 `chat`、`command`、`all`；
- `duration` 可为 `permanent`，或正整数加 `m`、`h`、`d`、`w`，最长十年；
- `superuser_bypass=true` 表示该用户虽有记录但运行时仍会绕过封禁；
- `notification` 是私信通知尝试结果，通知失败不会回滚封禁操作；
- `POST` 和 `DELETE` 都必须携带审计请求头。

## 6.5 回复履约对账页面

Base path：`/api/v2/reply-fulfillments`

| 方法 | 路径 | 权限 | 用途 |
| --- | --- | --- | --- |
| `GET` | `/fulfillments?status=&limit=20&offset=0` | `reply_fulfillment:read` | 分页列出履约最小身份与派生状态 |
| `GET` | `/fulfillments/{fulfillment_id}` | `reply_fulfillment:read` | 获取履约详情（含核对正文） |
| `POST` | `/fulfillments/{fulfillment_id}/confirm-delivered` | `reply_fulfillment:manage` | 确认送达 |
| `POST` | `/fulfillments/{fulfillment_id}/confirm-not-delivered` | `reply_fulfillment:manage` | 确认未送达 |
| `POST` | `/fulfillments/{fulfillment_id}/commitments/{commitment_type}/resume` | `reply_fulfillment:manage` | 续跑指定失败承诺 |

派生状态固定为：`not_started`、`pending_confirmation`、`processing`、`needs_disposition`、`completed`、`not_delivered`。

对接注意事项：

- 列表与详情绝不返回回复正文或承诺载荷；列表只返回最小身份、派生状态、时间、稳定错误码与正文指纹 `reply_fingerprint`；
- 只有 `pending_confirmation` 状态的详情返回 `reply_content` 核对正文，其他状态一律为 `null`；
- 确认送达请求体为 `{"platform_message_id": "..."}`，平台消息 ID 可缺省；同一平台 ID 重放幂等，不同平台 ID 返回 `409`；
- 确认未送达不可对已送达记录翻案；确认未送达与承诺续跑出现状态冲突时返回 `409`，未知承诺类型返回 `422`，履约不存在返回 `404`；
- 三个写接口都必须携带 `X-Komari-Change-Reason` 与显式 `X-Request-ID`（缺失 `400`、格式非法 `422`）；
- 后端审计日志只记录操作者、request ID、动作、目标哈希与安全结果，前端不得依赖接口响应之外的原始 ID 回显。

## 7. 知识库与帮助库页面

### 8.1 知识库

Base path：`/api/v2/komari-knowledge`

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/knowledge?q=&category=&limit=20&offset=0` | 筛选和分页 |
| `GET` | `/knowledge/{id}` | 获取详情 |
| `POST` | `/knowledge` | 创建 |
| `PATCH` | `/knowledge/{id}` | 局部更新 |
| `DELETE` | `/knowledge/{id}` | 删除，成功返回 `204` |
| `POST` | `/search` | 测试实际检索结果 |

知识分类：`general`、`character`、`setting`、`plot`、`other`、`custom`。创建时 `content` 和非空 `keywords` 必填；检索请求为 `{"query":"关键词","limit":5}`。

### 8.2 帮助库

Base path：`/api/v2/komari-help`

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/help?q=&category=&limit=20&offset=0` | 筛选和分页 |
| `GET` | `/help/{id}` | 获取详情 |
| `POST` | `/help` | 创建 |
| `PATCH` | `/help/{id}` | 局部更新 |
| `DELETE` | `/help/{id}` | 删除，成功返回 `204` |
| `POST` | `/search` | 测试实际检索结果 |
| `POST` | `/scan` | 扫描并同步插件帮助，重复执行可能返回 `409` |

帮助分类：`command`、`feature`、`faq`、`other`。创建时 `title`、`content` 必填；`keywords`、`plugin_name`、`notes` 可选。

知识库和帮助库的 GET/搜索需要对应读权限，增删改和帮助扫描需要对应写权限。目前这些接口不要求 `X-Komari-Change-Reason`。

## 8. 记忆库页面

Base path：`/api/v2/komari-memory`

| 数据区 | 端点 |
| --- | --- |
| 对话总结失败队列 | `GET /conversation-dead-letters`、`POST /conversation-dead-letters/{group_id}/{snapshot_id}/requeue` |
| 对话记忆 | `GET/POST /conversations`、`GET/PATCH/DELETE /conversations/{id}` |
| 用户画像 | `GET /user-profiles`、`GET/PUT/DELETE /user-profiles/{group_id}/{user_id}` |
| 互动事件 | `GET /interactions`、`GET/PATCH/DELETE /interactions/{event_id}` |

对话记忆、用户画像和互动事件列表统一使用 `items`、`total`、`limit`、`offset`，单页 `limit` 为 1～100；失败队列响应只有 `items` 和 `limit`。主要筛选项：

- 对话记忆：`group_id`、`participant`、`q`；
- 用户画像：`group_id`、`user_id`、`q`；
- 互动事件：`user_id`、`q`。

用户画像 PUT 的正文是画像 JSON 本身，不要额外包 `value` 或 `profile`；重要度通过查询参数 `importance=1..5` 传递。路径中的 `user_id` 与正文中的 `user_id` 如果同时存在必须一致。

读操作需要 `memory:read`，写操作和失败快照重新入队需要 `memory:write`。当前这些写接口不要求审计请求头。

## 9. Agent Run 日志页面

Base path：`/api/v2/agent-run-logs`

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/runs` | 查询 Agent Run 列表；仅当前页从 JSONL 临时生成预览 |
| `GET` | `/runs/{run_id}` | 获取一条完整 JSONL v3 任务日志 |

列表筛选参数：

- `date=YYYY-MM-DD`，指定后查询单日；
- `days=1..90`，默认 7；
- `run_type`、`task_kind`、`origin=normal|debug`；
- `trace_id`、`model`、`method`；
- `status=success|error|cancelled`；
- `limit=1..100`、`offset>=0`。

详情会返回完整业务输入、输出、prompt/messages、reasoning、工具参数与结果，前端必须把该页面视为最高敏感度运维数据，不得写入浏览器日志、错误上报或公开页面。后端只过滤显式凭据，并把图片 URL、base64、bytes 与渲染图片替换为 MIME/长度/字节数/SHA-256 摘要。debug 私聊诊断仍使用另一套脱敏投影，不等同于此接口。

PostgreSQL 只保存可重建的定位元数据；列表预览来自当前页命中的 JSONL。PG 索引不可用时读取器自动降级扫描保留期文件，读取器整体未初始化时返回 `503`。稳定定位键为 `run_id`。

## 9.5 Komari Search 提供者描述

Base path：`/api/v2/komari-search`

| 方法 | 路径 | 权限 | 用途 |
| --- | --- | --- | --- |
| `GET` | `/provider-descriptors` | `search:read` | 获取搜索提供者及其动态配置字段描述 |

该端点是无参数只读接口：只发送 Bearer Token，不携带请求体，也没有查询参数或路径参数。

响应形状固定为四个键：`current_provider` 是默认搜索提供者，`available_providers` 是可选提供者 ID；`common_fields` 包含通用搜索、抓取和熔断配置，`providers` 按 `tavily`、`exa` 分组返回专用字段。

每个字段包含 `field_name`、`field_type`、`description`、`default` 和 `secret`。这些数据由 `komari_search` 的 Pydantic Schema 动态生成，前端不得硬编码字段清单；`secret=true` 的字段输入和日志处理应遵循动态配置页面的秘密值规则。

边界约定：

- 本端点只表达 provider 条件字段（通用字段 + 按提供者分组的专用字段），不承载动态配置页面的视觉分区元数据：响应与 OpenAPI 中都没有 `sections` 或 `section_id`，前端不要在这里查找分区信息，也不要给搜索表单套用动态配置页面的 `sections` 归组逻辑；
- 响应形状保持不变，前端以 `common_fields` 与 `providers[].fields` 作为该表单的唯一字段来源。

## 10. 前端实现优先级与验收清单

建议按以下顺序接入：

1. 公共 Bearer 客户端、权限错误页、统一错误解析；
2. 配置资源与字段编辑，正确展示秘密值和生效模式；
3. Prompt 编辑器，实现 revision 冲突处理和草稿保留；
4. 公告群选择、幂等提交和逐群结果；
5. 用户封禁；
6. 知识库、帮助库、记忆库 CRUD；
7. 搜索提供者动态表单；
8. Agent Run 日志筛选与完整详情，并为正文区域增加敏感数据提示。

联调验收时至少确认：

- 所有请求都携带 Bearer Token；
- `401` 与 `403` 的页面行为不同；
- 所有审计写接口都携带非空 `X-Komari-Change-Reason`；
- Prompt 写入携带最新 `If-Match`，`409` 不会覆盖本地草稿；
- `204`、字符串 `detail`、对象/数组 `detail` 均可处理；
- 秘密字段掩码不会被回写；
- 配置表单按 `sections` 的数组顺序渲染分区，字段按 `field_metadata.section_id` 归组，`section_id=null` 的字段显示在“未分区”区域，且不按字段名前缀或硬编码清单猜归属；
- 分区元数据不参与值渲染：`values` 与 `field_states` 是唯一取值来源，`sections` 不承载任何配置值，也不能绕过秘密字段掩码；
- 搜索提供者表单只使用 provider-descriptors 返回的 `common_fields` 与 `providers[].fields`，不依赖 `sections` / `section_id`；
- `restart_required=true` 会明确提示重启；
- 公告重试不会生成新的 request ID，也不会因 HTTP `200` 忽略单群失败；
- 前端生产 Origin 已加入 CORS 白名单。

## 11. 后端运行说明

- 动态配置存储于 PostgreSQL 强类型单行表 `komari_<插件>_config`（14 张，迁移 0002 建表），旧 JSONB KV 表 `komari_plugin_configs` 仅保留存量数据、运行时不读写；
- Jev Prompt 存储于 `komari_prompt_komari_decision`。
- 聊天与总结 Prompt 统一存储于 DSH。
- 初始数据文件不是运行时回退来源。
- 业务插件自己的管理 API 挂载逻辑已经移除，统一由本插件注册；
- 知识库或帮助库依赖未初始化时，对应接口可能返回 `503`；
- FastAPI OpenAPI 是字段级类型、格式和长度限制的最终机器可读契约，前端类型应优先从 OpenAPI 生成或定期校对。
