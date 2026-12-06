---
status: accepted
---

# Jev 判定提示词按 TypeSafe `instructions` 与 `criteria` 分列建模

本记录确认 `komari_decision` 的 PostgreSQL 提示词表结构、初始资产字段以及发往 TypeSafe System One 的 `state` / `questions` 载荷形态。
本决策延续 [ADR-0011](0011-versioned-database-initial-data.md) 的版本化初始资产与无兼容破坏性升级原则，以及 [ADR-0021](0021-v2-single-baseline-migration.md) 的 `v2.0` 单基线迁移约束。
代码实施与测试更新需单独授权。

确认日期：2026-12-02（Asia/Shanghai，UTC+8）。
核对基线：`dev`，`d85ad9bfcc1388f05a885f58021aecb9d7d77ff2`。

## 背景

`komari_prompt_komari_decision` 此前仅有 4 个粗粒度文本列（`role_description`、`reply_eligibility`、`retention_purpose`、`summary_recognition`）。
运行时 `build_questions` 将安全提示、`role_description`、完整任务文本与多余的 `labels` 列表一并塞入每个问题的 `instructions` 字典，两个 `Choice` 问题的 `criteria` 全部传入 `None`，而 `summary_request`（`Noul`）的 `NoulCriteria` 硬编码在代码中。

这种组装方式偏离 TypeSafe System One 的官方用法：

- `Choice` 业务选项（`required` / `optional` / `silent`、`candidate` / `noise`）的边界定义未放入 `criteria`，仅靠键名难以传达语义边界，同时 `instructions` 中的 `labels` 属于冗余字段；
- `Noul` 的硬编码 `criteria` 与数据库中的可编辑文案脱离同步，管理员修改文案后容易出现指令与标准方向冲突；
- `role_description` 包含只服务于回应资格的角色性格与兴趣设定，复制到所有问题的 `instructions` 中既产生多余 token，也对保留用途和群总结请求判定形成无关干扰。

## 决策

### 1. 强类型表扩展为 11 个纯文本列

将 `KomariDecisionPromptSchema`（表 `komari_prompt_komari_decision`）调整为 11 个非空 `TEXT` 列：保留 `role_description`，三个判定问题统一采用 `<question_id>_instruction` 与 `<question_id>_criteria_<option>` 前缀命名，与发往模型的固定问题 ID 一一对应：

- 共享角色背景：`role_description`
- 回应资格（`Choice`）：`reply_eligibility_instruction`、`reply_eligibility_criteria_required`、`reply_eligibility_criteria_optional`、`reply_eligibility_criteria_silent`
- 保留用途（`Choice`）：`retention_purpose_instruction`、`retention_purpose_criteria_candidate`、`retention_purpose_criteria_noise`
- 群总结请求（`Noul`）：`summary_request_instruction`、`summary_request_criteria_true`、`summary_request_criteria_false`

全部 `criteria` 列保持为纯文本字符串，直接复用现有 `PromptStorage`、`seed_bootstrap`、内容预算校验以及 `/api/v2/komari-management-prompt` 的字段白名单与单字段 `PATCH` 能力，不引入嵌套 JSON 字段（其中提示词内容预算约束已由 [ADR-0024](0024-remove-prompt-length-limits.md) 移除，改为仅校验非空白与合法 UTF-8）。
同步将 `summary_request` 的 `true` / `false` 判定标准迁入数据库与 `komari_bot/db/initial_data/decision_prompt.yaml`，删除 `jev_input.py` 中的硬编码 `NoulCriteria`。

### 2. 对齐 TypeSafe 官方载荷结构

- **共享背景入 `state`**：`role_description` 收窄为通用的角色身份与群聊判定上下文，放入 `state` 顶层同名键 `state["role_description"]`，与 `state["security"]` 并列、隔离在 `state["untrusted_group_conversation"]` 之外，每次请求只发送一次。小鞠的安静性格与兴趣范围归回 `reply_eligibility` 自身文案，不再传给 `retention_purpose` 与 `summary_request`。
- **问题指令用纯字符串**：每个问题的 `instructions` 直接传入对应 `*_instruction` 纯字符串（在文案中用反引号指向目标字段路径，如 `` `untrusted_group_conversation.target` ``），移除多余的 `labels` 键以及问题级 `{"security", "role", "task"}` 字典包装。不可信数据的安全边界统一由 `state["security"]` 与 `state["untrusted_group_conversation"]["notice"]` 承担。
- **分选项标准入 `criteria`**：两个 `Choice` 的 `criteria` 映射各选项名到对应 `*_criteria_*` 文本；`summary_request` 的 `Noul.criteria` 由 `summary_request_criteria_true` 与 `summary_request_criteria_false` 构造 `NoulCriteria`。
- **脱敏边界不变**：11 个 Prompt 字段仍在请求边界按冻结凭据与媒体规则脱敏后分别写入 `state["role_description"]` 与 `questions`，不改写持久化快照。

### 3. 直接更新 `v2.0` 单基线迁移

仓库当前最新标签为 `v1.3.2`，尚未发布任何 `v2.0.0` 正式版或测试版标签。
因此直接更新 `migrations/versions/0001_v2_baseline.py` 中 `komari_prompt_komari_decision` 的建表 DDL，不新增迁移脚本，亦不提供旧 4 列的双读双写兼容。

## 排除的方案

- **保持 4 列并在列值内嵌 JSON/YAML 运行时解析**：破坏强类型列即契约的设计，写接口缺乏语法校验，且单选项编辑容易误改同列其余内容。
- **保留旧 4 列名仅新增 `*_criteria_*` 或沿用 `summary_recognition_*`**：`v2.0` 尚未发版，无线上兼容负担；统一按 `<question_id>_instruction` / `<question_id>_criteria_<option>` 命名能与请求问题 ID 严格对应，并在管理接口按字母排序时自然分组。
- **在每个问题的 `instructions` 中保留 `{"security", "task"}` 字典包装或继续携带 `role_description`**：与 TypeSafe 官方推荐的简洁纯字符串指令相悖，且在 `state` 已有双层安全声明的前提下重复发送问题级安全提示没有额外收益。
- **保留 `NoulCriteria` 代码硬编码或完全移除 `NoulCriteria`**：硬编码会与数据库文案脱离同步；移除则会削弱群总结请求在边界案例上的区分度。
- **新增 `0002` Alembic 迁移脚本**：在发版前新增迁移会打破 [ADR-0021](0021-v2-single-baseline-migration.md) 确立的单基线形态，重新累积历史迁移负担。
