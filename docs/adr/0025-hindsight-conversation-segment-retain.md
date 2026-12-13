---
status: accepted
---

# 按群聚合成记忆对话片段异步写入 Hindsight

本记录将 Hindsight 长期记忆写入从“单条用户消息与单条角色回复各自立即提交 JSON 文档”调整为“按群在 Redis 暂存并聚合成可读记忆对话片段后异步覆盖提交”，部分替代 [ADR-0015](0015-hindsight-memory-replacement.md) 中的单条候选即时写入、回复前写入阻塞、独立 `reply:` 履约提交与零缓冲重试条款，并同步将 [ADR-0008](0008-reply-fulfillment-workflow-ownership.md) 的固定送达后承诺集合从四项精简为三项。

[ADR-0026](0026-remove-reply-fulfillment.md) 取代本记录中全部回复履约相关条款。
回复履约表、子承诺与 `fulfillment_id` 幂等键均已删除；角色回复历史改由 `komari_chat` 在同步直发送达后尽力写入。
「群对话片段暂存 + 异步覆盖提交」本体的记忆写入规则继续有效，本记录状态保持 `accepted`。

确认日期：2026-12-07（Asia/Shanghai，UTC+8）。

## 背景

既有实现存在两条割裂的单条写入链路：用户侧每条 `memory_candidate=True` 的消息立即提交一份嵌套元信息 JSON 的 `candidate:` 文档（且在触发回复时阻塞回复生成），角色回复则在回复履约中单独冻结为一份只含 `reply_content` 的 `reply:` 文档。两路均未传入 `context`，也不包含相邻多轮对白上下文。

对照 Hindsight 官方《Structuring Chat Logs for Agent Memory》与 Retain API 建议，Hindsight 依赖后台 LLM 从文本中抽取事实、实体与时间关系；单条碎片化 JSON 不仅频繁触发后台提取，还容易丢失跨回合指代、说话人归属与问答因果，且缺乏 `context` 引导模型区分客观世界事实与角色亲历。

## 决策

### 1. 按群聚合为不可变记忆对话片段，采用独立稳定 `document_id` 覆盖写入

- **聚合与切分**：同一获准群内的记忆候选与已送达角色回复先写入群级对话缓冲，满足以下任一条件时封口成一份不可变的记忆对话片段并异步提交：
  - 群内连续 **5 分钟** 无新合格消息（静默超时，为主边界）；
  - 缓冲累计达到 **25 条** 发言；
  - 渲染正文达到 **16 KiB** UTF-8 字节；
  - 距离片段首条发言超过 **30 分钟**（最长驻留时限）。
- **配置面极简**：上述切分与容量阈值先以内置常量落地，不新增动态配置项或管理表单字段。
- **写入模式与版本过渡**：每个已封口片段基于确定性身份生成新版 `document_id`（前缀 `komari-online-v2-`）和 `operation_id`，以 `update_mode="replace"` 与 `retain_async=True` 幂等提交。Hindsight 中既有的 `komari-online-v1-*` 历史单条文档保持不动，不执行离线清洗或重导。

### 2. 合并用户消息与已送达角色回复，精简回复履约承诺

- **统一对话时间线**：角色回复在平台返回 `delivered` 后并入对应群的对话缓冲，与群成员发言处于同一时间线与同一份记忆对话片段中；`not_delivered` 回复不进入长期记忆。（ADR-0026 取代了原「经 `assistant_reply_history` 承诺按 `fulfillment_id` 幂等并入」的履约细节。）
- **移除 `hindsight_memory` 履约承诺**：送达记忆不作为独立子承诺执行。ADR-0026 起整个子承诺机制与 `komari_chat_reply_fulfillment_commitments` 表均已删除，本条只保留「送达记忆不单独提交」这一结论。

### 3. 解除回复前写入阻塞，保持召回可用性底线与 Jev 过滤边界

- **解耦写入与回复**：生成聊天回复前不再要求先拿到当前消息的 Hindsight 写入接收确认；当前发言与近期对白继续由近期上下文提供给回复模型。回复前仍强制校验 Hindsight 服务与 `recall` 可用，延续 [ADR-0015](0015-hindsight-memory-replacement.md)“记忆服务不可用时暂停回复”的底线。
- **保留 Jev 3x2 过滤**：进入群对话缓冲的消息范围沿用现有 Jev 3x2 去向矩阵，仅收录 `memory_candidate=True` 的消息与已送达角色回复，继续排除 `silent + noise` 噪音消息，不改动 `komari_decision` 判定逻辑与提示词。
- **聊天封禁用户消息**：沿用现行语义，被 `chat` 封禁用户仅压制角色回复，其 `memory_candidate=True` 消息仍进入近期上下文与群对话缓冲，保持多人对话完整。

### 4. Redis 有界缓冲、故障恢复与群准入边界

- **存储与容量上限**：群活跃对话缓冲与已封口待提交队列存放于 Redis（独立键空间，不与近期上下文键混用，不新增 PostgreSQL 表）。单群最多保留 **8 个** 已封口待提交片段，超限时按先进先出淘汰最旧片段，单片段最长保留 **24 小时**。
- **后台刷盘与优雅退出**：后台任务按固定扫描与退避节奏执行封口与提交。进程优雅退出时在最多 **5 秒** 预算内尽力封口并提交当前活跃缓冲；预算耗尽仍未推完的已封口片段保留在 Redis 中，待下次启动后由后台任务自动续推。接受极端主机宕机或 Redis 数据丢失导致未提交缓冲遗失的代价，换取不建设重型数据库持久补写队列的简洁架构。
- **动态绑定目标配置**：已封口待提交片段在真正提交时读取当前生效的 Hindsight 目标配置（`target_fingerprint`）构造 `HindsightRetainRequest`，使运维调整服务地址或切换目标库后未提交片段能够顺利推进；若服务端返回不可恢复的 `document_conflict` 等永久性错误，则丢弃该片段并记录安全诊断。
- **严格守住提交前准入时点**：遵循 [ADR-0014](0014-shared-memory-admission-boundary.md)，封口提交前必须复查来源群准入状态；若此时来源群已受限，直接拒绝提交并清空该群本地待提交缓冲，不引入按群休眠恢复机制。已获 Hindsight 接收确认的共享记忆仍不随来源群后续受限而撤回或休眠。

### 5. 可读群聊对白格式、时区与 `context` 注入

- **单行对白与防注入**：正文放弃嵌套元信息 JSON，改为按时间排序的可读群聊对白文本。每条发言严格占一行，正文内部的换行符转义为字面 `\n`，防止用户消息伪造时间戳与说话人行。
- **时间与时区**：行内时间戳按进程/容器 `TZ` 环境变量决定的本地带时区时间渲染（例如 `TZ=Asia/Shanghai` 时为 `2026-12-07 00:15:00+08:00`），API `timestamp` 字段同步传入带时区时间，便于 Hindsight 准确解析“昨天/今晚/明天”等相对时间。
- **说话人标注**：群成员标注为 `群角色名或昵称 (QQ:账号)`（该群已绑定角色名时优先使用角色名，否则回退群昵称），角色自身标注为 `角色昵称 (角色)`。兼顾群内称呼语境与跨群共享记忆中的同一用户实体归并。
- **引用摘录与图片占位**：若消息引用了本片段内已有发言，标明回复目标说话人；若引用了片段外早期消息，在行内附简短只读候选证据摘录，不将其提升为独立记忆候选。纯图无描述使用 `[图片]` 占位，存在图片描述时附简短描述。
- **显式 `context`**：每次 retain 调用通过 Hindsight `context` 字段显式说明来源群编号、多人群聊场景、说话人标识约定以及角色名称，协助 Hindsight 区分客观事实与角色亲历；`HindsightRetainRequest` 协议升级至 v2，将 `context` 纳入载荷摘要与幂等校验。

## 排除的方案

- **使用按群/按日滚动 `document_id` 搭配官方 `update_mode="append"`**：`append` 依赖服务端启用原文存储（`HINDSIGHT_API_STORE_DOCUMENT_TEXT=true`）；高频逐条追加仍会高频触发后台提取，且在请求超时而服务端已落盘时重试存在同一内容重复拼接风险。本地按静默窗口攒批加 `replace` 覆盖写入可保证严格幂等且对服务端原文存储设置无强依赖。
- **保留单条即时写入，仅修改正文格式并附带背景消息**：无法消除“每条消息和每次回复各触发一次后台提取”的写入放大，也容易在相邻单条文档中重复抽取同一段背景事实。
- **新建 PostgreSQL 对话缓冲表做全量持久化**：需要引入新表、Alembic 迁移、行锁租约与定期墓碑清理，实质推翻 [ADR-0015](0015-hindsight-memory-replacement.md) 不建普通消息持久队列的取舍；Redis 有界缓冲已能覆盖 Hindsight 短时不可用与 Bot 容器重启场景。
- **每次角色回复送达后立即封口刷盘**：会把与角色连续来回的多轮对话割裂为多份两行短文档，破坏上下文连续性。
- **将群准入时点前移到入缓冲时刻或引入受限群休眠**：前者违背 [ADR-0014](0014-shared-memory-admission-boundary.md) 提交前拒绝受限群进入记忆接收的原则，后者重新引入已废止的按群休眠状态机。

## 影响

- **跨插件边界不变**：遵循 [ADR-0006](0006-cross-plugin-top-level-imports-decision-contracts.md)，`komari_memory` 继续只负责官方 Hindsight SDK 协议与会话（新增 `context` 支持与 v2 协议标识），不反向依赖 `komari_chat`、`character_binding` 或 `group_admission`；群对话缓冲、封口渲染与后台刷盘由 `komari_chat` 借助 `komari_context` Redis 客户端与 `komari_memory` 顶层暴露面完成。
- **可观测性与验收**：决策日志记录消息入缓冲结果，刷盘任务记录安全诊断码（不泄漏消息原文或凭据）；回复履约管理运维面已由 ADR-0026 整体删除，不再有子承诺可观测面。
- **ADR 关联**：[ADR-0015](0015-hindsight-memory-replacement.md) 保持 `accepted`，上述明确列出的变更点以本 ADR 为准；[ADR-0008](0008-reply-fulfillment-workflow-ownership.md) 已由 [ADR-0026](0026-remove-reply-fulfillment.md) 取代（`superseded by ADR-0026`）；[ADR-0014](0014-shared-memory-admission-boundary.md) 全部约束继续有效。
