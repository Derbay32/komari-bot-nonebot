# Komari Memory

本插件是 Hindsight 共享长期记忆的调用侧。
本插件不维护对话摘要、用户画像、互动历史或忘却任务。

## 代码边界

保留文件：

- `__init__.py`
- `config_schema.py`
- `services/config_interface.py`
- `services/hindsight_service.py`
- `services/hindsight_retain.py`

顶层只暴露：

- `KomariMemoryConfigSchema`
- `HindsightMemoryService`
- `HindsightRecallSession`
- `HindsightRetainRequest`
- `HindsightUnavailableError`
- `get_hindsight_memory`

TSK-197 已删除旧 agent、core、database、handlers、repositories、api、
prompt_schema 与旧服务文件。
旧总结、画像、互动与忘却 worker 不再注册。

## 生命周期

1. 插件启动时创建一个稳定 caller。
2. 启动探测最多执行一次。
3. 配置读取失败或探测失败时记录安全诊断。
4. 探测失败不影响其他插件启动。
5. 插件关闭时只关闭自有客户端与在途会话。
6. 插件关闭时不关闭 Redis 与共享 ORM。

## 配置

配置表为 `komari_memory_config`。
正文只有 5 个字段：

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `hindsight_base_url` | `""` | Hindsight 服务基础地址 |
| `hindsight_api_key` | `""` | Hindsight 服务凭据 |
| `hindsight_bank_id` | `""` | 共享记忆库标识 |
| `hindsight_request_timeout_seconds` | `10.0` | 单次请求超时 |
| `hindsight_recovery_interval_seconds` | `30.0` | 失败后恢复探测最小间隔 |

`hindsight_api_key` 标记为秘密字段。
共享记忆是聊天的必需依赖，不提供停用开关。
`startup_required=False` 保留。

## 召回

1. 每次回复任务打开一个会话。
2. 会话开始时读取一次设置快照。
3. 会话复用一个官方客户端。
4. 聊天只执行一次自动召回。
5. 模型工具 `recall_memory` 复用同一会话。
6. 召回失败时停止本次回复。
7. 空召回视为成功。
8. 召回内容经 `UntrustedContext(source_type="memory")` 进入非 system 上下文。
9. 不按来源群过滤已接收记忆。
10. 工具参数不能选择 bank、地址或凭据。

## 写入

1. 写入由 `komari_chat` 的群对话片段刷盘编排器发起，本插件只提供调用侧。
2. 只有已确认送达的角色回复才可能进入片段；用户消息与角色回复合并为同一份对白。
3. 片段身份取自群标识与片段内有序事件标识；同一片段重放得到同一文档身份。
4. 提交时按当前生效设置动态绑定目标并打开会话，不保存逐条回复请求。
5. 接收确认表示 Hindsight 已接收。
6. 接收确认不表示提取或索引已完成。
7. 片段写入失败不撤销已确认送达事实；由调用方按安全码退避或丢弃。

### 在线写入协议 v2

`HindsightRetainRequest` 是不可变请求值对象。
协议版本为 `2`，文档前缀为 `komari-online-v2-`。

序列化字段固定为 `version`、`target_fingerprint`、`source_id`、`content`、
`timestamp`、`metadata`、`context` 七项。
`from_json()` 只接受与规范形态逐字一致的对象。
版本 `1` 载荷与缺失、多余或非规范字段一律拒绝。

`context` 是可选字段，默认 `None`。
提供时必须是非纯空白字符串，且为无 NUL 的合法 UTF-8。
`context` 进入 `payload_sha256` 与 `operation_id` 派生。
修改 `context` 会改变载荷摘要与操作标识。

写入使用官方 SDK `aretain_batch`：

| 位置 | 取值 |
| --- | --- |
| batch `bank_id` | 会话设置中的 bank 标识 |
| batch `items` | 单元素列表，`items_count` 必须为 `1` |
| batch `document_id` | `request.document_id` |
| batch `retain_async` | `True` |
| batch `operation_id` | `request.operation_id` |
| item `update_mode` | `replace` |
| item `context` | `request.context`，为 `None` 时不传入 |

保留元数据写入 `komari_online_*` 键，`komari_online_schema` 为 `2`。
调用方 `metadata` 不能使用该前缀。

### 幂等预检

提交前按 `document_id` 读取既有文档。
以下全部一致时视为幂等已接收，不再发送写入：

- 文档 `id`
- 文档 `bank_id`
- `original_text` 与 `request.content` 逐字相同
- 业务 `metadata` 与保留元数据全部相同

任一项不一致，包括仅 `context` 变化导致 `komari_online_payload_sha256`
或 `komari_online_operation_id` 不同，都返回 `document_conflict`。
`document_conflict` 是永久失败，不触发恢复冷却，也不覆盖既有文档。

### 历史文档

`update_mode="replace"` 只作用于 `komari-online-v2-*` 文档。
既有的 `komari-online-v1-*` 单条历史文档保持不动。
本插件不执行离线清洗或重导。

## 正式来源存储

旧四层表仍保留在数据库中：

- `komari_memory_conversations`
- `komari_memory_user_profile`
- `komari_memory_interaction_history`
- 旧实体与兼容历史表

运行时不读取这些表。
迁移 `0030` 不删除这些表、向量、来源索引或旧任务表。
运维在停写窗口内用 `scripts/migrate_memory_to_hindsight.py` 一次性导出。
导出完成后再由运维处置来源存储。
代码退役不表示生产数据已迁移或删除。

## 验证

Hindsight 行为使用 SDK 边界替身验证。
近期上下文上限使用真实本地 Redis 验证。
迁移链使用真实 PostgreSQL 一次性库验证。
验收命令：

```bash
poetry run pytest tests/komari_memory tests/komari_context
poetry run pytest tests/db/test_v2_baseline_migration.py
poetry run python -m komari_bot.db.orm_bootstrap check
```
