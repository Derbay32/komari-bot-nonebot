---
status: accepted
---

# 移除提示词业务长度限制并保留 DSH 管道传输防线

本记录明确系统内全部提示词（DSH 聊天与群聊总结系统提示词、PostgreSQL Jev 判定提示词以及两类离线初始资产）移除业务长度限制后的校验与传输边界，部分替代 [ADR-0022](0022-jev-prompt-criteria-structure.md) 与 [ADR-0023](0023-dsh-prompt-seed-bootstrap.md) 中“提示词复用 `CONTENT_TEXT_BUDGET` 内容预算校验”的约束。

确认日期：2026-12-07（Asia/Shanghai，UTC+8）。

## 背景

`CONTENT_TEXT_BUDGET` 将单段文本限制在 12,000 字符、36,000 UTF-8 字节与 6,000 估算 token 内。对于中文提示词，按每 3 字节估算 1 token 的规则，约 6,000 字就会触发上限。对受鉴权管理员维护的提示词施加偏短的业务长度预算缺乏实际收益，同时 DSH 运行时还存在 `MAX_PROMPT_CHARS`（128 KiB 字符）检查，以及 Python 与 Node 私有管道控制参数 `MAX_CONTROL_ARGS_BYTES`（64 KiB）的更窄传输上限——写入约 2 万字以上中文提示词时会触发协议错误并被 HTTP 管理接口误映射为 `503`。

## 决策

### 1. 移除全部提示词路径的业务长度限制

- **适用范围**：统一覆盖 DSH 系统提示词（`PUT /api/v2/komari-agent/prompts/{kind}`、`agent_prompts.yaml`）、PostgreSQL Jev 判定提示词（`PromptStorage` 的 `validate_prompt_values` 与 `validate_prompt_snapshot`、`/api/v2/komari-management-prompt`、`decision_prompt.yaml`）以及 `seed_bootstrap` 离线播种校验。
- **DSH 运行时对齐**：同步移除 DSH 业务与管理层的 `MAX_PROMPT_CHARS` 常量及对应字符数检查（`protocol.ts`、`management.ts`、`business.ts`）。
- **最小基础校验**：所有提示词入口仍保留非空白字符串校验与合法 UTF-8 编码校验（拒绝孤立代理项等无法按 UTF-8 编码的文本），仅移除字符数、UTF-8 字节数与估算 token 数上限。
- **隔离非提示词模块**：`CONTENT_TEXT_BUDGET` 本身保持不变，知识库、帮助系统、抽签、轮盘、模型凭据等非提示词领域继续沿用既有预算。

### 2. DSH 私有管道保留有限防线并按操作放宽

- **按操作区分控制请求上限**：参照 `callback_data_limit` 的模式，在 Python 与 Node 协议层新增 `control_args_limit`，其余控制操作（provider、credential、binding 等）保持 `64 KiB`，仅将 `prompt.put` 的参数上限放宽至 `512 KiB`（可容纳约 17 万汉字）。
- **响应预留封装余量**：`MAX_CONTROL_RESULT_BYTES` 在 `512 KiB` 基础上预留 `4 KiB` 封装余量（`516 KiB`，位于 `1 MiB` 的 `MAX_FRAME_BYTES` 单帧上限内），确保写入成功的最大提示词在 `prompt.put` / `prompt.get` 返回外层 JSON 结构时不会触发 `control_result_too_large`。
- **明确 HTTP 错误语义**：`PUT /api/v2/komari-agent/prompts/{kind}` 在 HTTP 边界校验传输载荷大小，超过 `prompt.put` 传输上限时返回 HTTP `413` 与错误码 `payload_too_large`，与空白或非法 UTF-8 对应的 `422 invalid_prompt` 区分，不再将协议超限误报为 `503 unavailable`。

## 排除的方案

- **将 `prompt.put` / `prompt.get` 改为分块流式协议**：单帧 `512 KiB` 足以承载极长系统提示词，引入分块控制协议会显著增加 Python 与 Node 两端的状态机与协议维护成本。
- **全局放宽所有控制操作参数上限至 `512 KiB`**：provider、credential、binding 等配置载荷天然很小，按操作精准放宽无需扩大其余控制面的内存暴露面。
- **将超传输上限映射为 `422 invalid_prompt`**：内容格式非法与超过进程间单帧传输边界属于两类不同失败原因，使用 `413 payload_too_large` 便于调用方直接定位。
