---
status: accepted
---

# 移除回复履约机制并改用同步直发与尽力而为后置处理

本记录决定从 `komari_chat`、`komari_management`、`user_data` 与 `komari_context` 中彻底移除回复履约（reply fulfillment）状态机、持久化父子表、后台恢复 worker、人工对账接口及专属幂等账本，替代 [ADR-0008](0008-reply-fulfillment-workflow-ownership.md)，并相应更新 [ADR-0012](0012-unified-group-admission.md) 与 [ADR-0025](0025-hindsight-conversation-segment-retain.md) 中与回复履约相关的聊天条款。

确认日期：2026-12-13（Asia/Shanghai，UTC+8）。

## 背景

[ADR-0008](0008-reply-fulfillment-workflow-ownership.md) 为群聊回复引入了类似事务性 Outbox 的父子表持久化、执行租约、指数退避重试、待确认回复人工对账 API、告警去重、30 天墓碑保护期，以及下游专属的好感度幂等账本与 Redis `chat_commit` 防重键。对于单角色 QQ 群聊伙伴而言，这套机制远超聊天业务需要的可靠性边界，带来大量跨插件代码、配置项、数据库表与测试维护负担。

## 决策

### 1. 移除回复履约与专属下游幂等设施

- **`komari_chat`**：删除 `reply_fulfillment_*` 工作流、承诺执行器、仓储、领域值对象、告警与运维服务，移除后台恢复 worker，删除 `komari_chat_config` 中的 8 个 `reply_fulfillment_*` 配置项（含回复时效 `reply_fulfillment_freshness_seconds` 与对应 CHECK 约束），顶层 `__all__` 不再暴露履约运维接口与异常。
- **`komari_management`**：删除 `/api/v2/komari-management-reply-fulfillment` 路由与 `reply_fulfillment:read`、`reply_fulfillment:manage` 权限定义，不保留弃用 stub。
- **`user_data`**：删除仅服务回复履约的好感度幂等账本表 `user_favorability_adjustment_ledger` 以及 `adjust_user_favorability` 的 `operation_id`、`delete_favorability_operation`、`cleanup_favorability_operations` 接口。
- **`komari_context`**：删除 `RecentContextStore` 的 `push_message_once`、`delete_chat_commit_evidence` 以及 `RedisKeys.CHAT_COMMIT_STEP` 键，仅保留普通 `push_message`。

### 2. 简化发送边界与失败处理

- **两态发送**：[reply_delivery_onebot.py](../../komari_bot/plugins/komari_chat/services/reply_delivery_onebot.py) 保留「富文本发送遇到 `ActionFailed` 时降级纯文本重试一次」逻辑，将发送结果简化为成功（含可选 `platform_message_id`）与失败两态；超时、`NetworkError` 或未知异常统一按发送失败处理，不再区分待确认对账态，也不保留发送前回复时效丢弃逻辑。
- **统一失败善后**：发送失败（包括两次 `ActionFailed`、超时、网络异常等）统一交由 `report_reply_failure(stage="deliver", ...)` 记录日志、释放主动回复预占，并按既有 `error_notify_enabled` 与表情贴图规则执行通知与群内错误文案善后。

### 3. 请求内尽力执行后置动作

- 发送成功后，在当前请求内顺序执行三项后置动作：登记主动回复频控冷却、调整用户好感度、记录角色回复历史（写入近期上下文、并入群对话片段、通知 `komari_decision.observe_delivered_reply`）。
- 每项后置动作各自独立捕获异常并记录日志，单项失败不阻断其余项，不做持久化重试或人工续跑。
- 近期上下文的 `MessageSchema.message_id` 优先使用平台返回的 `platform_message_id`，缺失时回退为 `bot_{trigger_message_id}`；群对话片段的 `append_assistant_reply` 改用 `reply:{group_id}:{trigger_message_id}` 作为 `event_key`。

### 4. 预占、去重、准入与数据库迁移边界

- **主动回复预占**：保留 `ProactiveReservationService` 与 `ProactiveLease`，移除面向履约链的 `ReservationHandoff`；回复生成与平台发送共享同一个 `async with lease:` 作用域，发送成功时登记确认，失败或退出时自动释放。
- **事件去重**：删除回复履约的 `is_duplicate_event` 检查与保护期墓碑，统一依赖 `komari_decision` 的 `claim_handoff("chat")` 防止同一群消息重复触发回复。
- **群准入**：`komari_chat/services/admission_gate.py` 仅保留发送前的 `effect_business_admitted` 检查，删除回复履约专用的 `FACT_FINALIZATION` 与 `TECHNICAL_CLEANUP` 辅助函数；消息已发出后的三项后置动作直接执行。`group_admission` 插件本身的 `FACT_FINALIZATION` 仍由 `komari_custom` 使用，保持不变。
- **数据库迁移**：通过新增向前的 Alembic 迁移（`0002_remove_reply_fulfillment.py`）删除 `komari_chat_reply_fulfillments`、`komari_chat_reply_fulfillment_commitments`、`user_favorability_adjustment_ledger` 三张表以及 `komari_chat_config` 的 8 个 `reply_fulfillment_*` 列与时效 CHECK 约束，不改写既有 `0001_v2_baseline.py`。

## 排除的方案

- **保留好感度账本与 `chat_commit` 防重键以备后续复用**：全仓无其他调用方，保留孤立表与接口只会增加数据库和代码维护负担。
- **在发送超时或网络异常时乐观写入好感度与历史**：网络异常下可能并未发出，乐观写入会让近期上下文和长期记忆混入未说出口的对话；统一按失败处理语义更清晰。
- **保留内存异步重试队列**：单进程重启即丢失且增加并发状态复杂度，直接请求内尽力执行并记日志足以满足聊天场景需求。

## 影响

- [ADR-0008](0008-reply-fulfillment-workflow-ownership.md) 状态更新为 `superseded by ADR-0026`。
- [ADR-0012](0012-unified-group-admission.md) 与 [ADR-0025](0025-hindsight-conversation-segment-retain.md) 继续保持 `accepted`，但其中涉及聊天回复履约、`FACT_FINALIZATION` 送达承诺与按 `fulfillment_id` 幂等并入对话片段的条款以本记录为准。
- 极端情况下（如发送成功瞬间进程崩溃或下游瞬态故障），可能遗漏单次好感度更新、频控冷却或历史入缓冲；这是精简聊天链路主动接受的权衡。
