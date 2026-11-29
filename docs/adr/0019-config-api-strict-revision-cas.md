---
status: accepted
---

# 通用动态配置接口引入严格修订条件写入契约

本记录确认 `/api/v2/komari-management-config` 的版本校验与错误响应契约。
本决策替代 [ADR-0002](0002-management-api-v2.md) 中通用配置接口请求与响应结构保持不变的约定。
代码实施、工单拆分与生产部署仍需单独授权。

确认日期：2026-11-29（Asia/Shanghai，UTC+8）。
核对基线：`dev`，`9d8b13ac98beeb67d294a37c53e53b243ab99bc8`。
关联前置：管理面板 `KBC-27` 与 `KBC-29` 版本契约交接。

## 背景

通用配置更新入口此前调用服务端内部竞争重试方法。
该方法读取最新存储快照后重放单字段输入，无法拒绝打开较早的客户端表单。
读取接口返回至多 1 秒陈旧的内存模型，未绑定同一持久化快照的修订号。
部分配置表未关闭校验错误输入回显，拒绝非法密钥时存在回显原始输入的风险。

术语表中「策略修订」专指群聊准入策略版本。
本文中的 `revision` 仅指单个动态配置表的持久化快照修订号，不表示运行时已经生效。

## 决策

### 1. 版本作用域与读写传递格式

系统按单个配置资源 `resource_id` 维护正整数修订号 `revision`（不小于 1）。
列表接口 `GET /resources` 仅从静态配置类提取字段与分区元数据，不访问数据库，也不返回 `revision`。

详情响应 `ConfigResourceDetail` 新增 `revision: int` 与 `updated_at: datetime`（UTC RFC 3339），并同时设置响应头 `ETag: "<revision>"`。
共享跨域中间件 `ensure_management_cors` 增加 `expose_headers=["ETag"]`。

字段更新接口 `PATCH /resources/{resource_id}/fields/{field_name}` 保持请求体 `{"value": ...}`。
OpenAPI 将请求头 `If-Match` 声明为必填参数（`required: true`）。
服务端去除 `If-Match` 首尾空白后，只接受匹配 `^"[1-9][0-9]*"$` 的强 ETag。
系统不提供无条件覆盖写入的兼容分支。

保留 `POST /resources/{resource_id}/reload`。
该接口要求 `config:write` 权限与变更原因请求头，不要求 `If-Match`，成功时返回带最新 `revision`、`updated_at` 与 `ETag` 的 `ConfigResourceDetail`。

### 2. 读取基线、原子校验与并发响应归属

`GET /resources/{resource_id}` 每次直接读取 PostgreSQL，不使用 1 秒进程内陈旧缓存。
如果目标单行表尚无记录，读取流程经 `insert_if_absent_async` 初始化单行（`revision = 1`）。
服务端使用同一个 `ConfigSnapshot` 构造 `values`、`field_states`、`revision`、`updated_at` 与 `ETag`。
如果数据库不可访问或持久化数据损坏，接口返回 `503`。
服务端禁止在存储故障时返回内存缓存基线。

`PATCH` 禁止隐式初始化缺失数据库行。
服务端先校验资源与字段名存在，再在单个 PostgreSQL 事务内锁定并读取 `id = 1` 记录：

- 如果记录不存在或 `revision != expected_revision`，事务立即结束并返回 `409`。服务端不基于其他版本的兄弟字段执行跨字段校验。
- 如果 `revision == expected_revision`，服务端基于该版本完整记录合并新字段值并执行配置类校验。
- 如果提交值与当前存储值相同，服务端仍写入目标列并将 `revision` 加 1。该规则避免暴露秘密值相等性探测侧信道。
- 事务提交后，`PATCH` 的 `200` 响应固定使用本次 `UPDATE ... RETURNING` 快照构造。响应禁止混入其他并发请求的更高修订号。

进程内 `ConfigManager` 缓存仅在提交修订高于当前缓存修订时单调前进，不向低修订回退。

### 3. 持久化成功与运行时生效边界

只要 PostgreSQL 事务已提交新修订，`PATCH` 即返回 `200` 与本次提交的 `revision`。
运行时是否已接纳该修订通过 `field_states` 表达：

- 当字段 `apply_mode` 为 `"immediate"` 且本进程缓存修订不小于本次提交修订时，`effective_value` 返回脱敏后的已保存值。
- 当字段 `apply_mode` 为 `"immediate"` 但本进程缓存尚未达到本次提交修订时，`effective_value` 返回 `null`。
- `"rebuild"` 与 `"restart"` 字段保持既有 `effective_value = null` 规则。

`503` 仅用于持久化未完成或存储状态无法确认的故障。

### 4. 结构化错误码与零回显脱敏

保留公共鉴权 `401`、`403` 以及缺失 `X-Komari-Change-Reason` 的 `400` 响应约定。
本路由其余错误统一返回 `{"detail": {"code": "...", "message": "..."}}`，并在 OpenAPI `responses` 中公开声明 `ConfigErrorResponse`。
`detail.code` 固定为以下 9 个枚举值：

| 错误码 | HTTP 状态码 | 触发条件 |
| --- | --- | --- |
| `resource_not_found` | `404` | 未找到 `resource_id` |
| `precondition_required` | `428` | 缺少 `If-Match` 请求头 |
| `invalid_if_match` | `422` | `If-Match` 不符合正整数强 ETag 语法 |
| `revision_conflict` | `409` | 数据库无记录或当前 `revision` 与 `If-Match` 不一致 |
| `unknown_field` | `422` | 配置资源不存在指定 `field_name` |
| `invalid_request` | `422` | 请求体 JSON、结构或公共审计请求头格式非法 |
| `invalid_field_value` | `422` | 字段约束或跨字段校验未通过 |
| `storage_unavailable` | `503` | 数据库读写失败或持久化记录损坏 |
| `internal_error` | `500` | 未分类内部异常 |

全部 `TypedConfigModel` 默认启用 `hide_input_in_errors=True`。
路由层拦截请求校验异常并去除原始输入字段。
`invalid_field_value` 只输出字段路径与校验规则文案。
`secret=True` 字段禁止在错误响应、日志与审计记录中拼入任何输入片段。

### 5. 管理审计边界

缺失或非法 `If-Match`、非法请求体以及未知资源或字段在访问存储前直接拒绝，不写入变更审计。
进入存储写路径后，`management_audit_span` 只记录安全元数据：

- `PATCH` 记录 `expected_revision`、`new_revision`（失败时为 `null`）与 `result_code`（`succeeded`、`revision_conflict`、`invalid_field_value`、`storage_unavailable`）。
- `POST /reload` 记录 `new_revision` 与 `result_code`。
- 审计记录禁止包含任何配置旧值或新值。

## 排除的方案

- 请求体携带 `expected_revision`：与 `komari-agent`、`group-admission`、`komari-management-prompt` 既有的 `If-Match` 条件写约定割裂，不采纳。
- 冲突返回 `412`：同一设置页对接的其余 v2 条件写接口均使用 `409` 与 `revision_conflict`，统一使用 `409` 减少前端分支。
- 读取接口复用 1 秒内存缓存：刷新页面时可能返回旧修订基线，且在存储故障时无法故障关闭。
- 同值写入跳过修订递增：前端无法读取脱敏秘密字段原值。跳过递增会暴露秘密值相等性侧信道，还会增加连续保存分支。
- 落库成功但本地缓存未更新时返回 `503`：会掩盖已提交的新修订号，使前端误判为结果未知。通用配置统一使用 `effective_value = null` 表达生效未知。
