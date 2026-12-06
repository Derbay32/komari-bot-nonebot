---
status: accepted
---

# DSH 聊天与群聊总结系统提示词的版本化初始数据播种

本记录明确 DSH 聊天（`chat`）与群聊总结（`summary`）系统提示词在空缺时的离线自动初始化边界，部分替代 [ADR-0016](0016-dsh-agent-execution-migration.md) 中“不提供默认预设提示词初始资产、仅由操作者首次经管理 API 显式写入”的约束，并与 [ADR-0011](0011-versioned-database-initial-data.md) 的版本化初始资产与失败隔离原则对齐。

确认日期：2026-12-03（Asia/Shanghai，UTC+8）。

## 背景

在 [ADR-0016](0016-dsh-agent-execution-migration.md) 将聊天与群聊总结迁移至 DSH 后，仓库移除了旧 `scenes.yaml` 与对应 PostgreSQL 提示词表，`seed_bootstrap` 仅保留对 PostgreSQL 判定提示词（`komari_prompt_komari_decision`）的可选初始化。

新部署或新测试实例在仅完成模型连接与绑定配置后，DSH `data/dsh/cordis.patch.yml` 中 `komari-agent.chat.prompt` 与 `komari-agent.summary.prompt` 仍为空字符串，触发 `binding_unconfigured` 而无法开展聊天与总结业务。

## 决策

### 1. 统一归入 `seed_bootstrap` 启服前离线初始化

- 沿用与 System One（Jev 判定提示词）相同的初始化机制：通过 `python -m komari_bot.db.seed_bootstrap` 在容器 `docker/prestart.sh`（或本地启服前命令行）执行，不在 NoneBot 插件 `on_startup` 钩子中执行初始化，也不在业务请求期回退读取种子文件。
- 覆盖全部三类提示词：PostgreSQL 的 `komari_decision`（11 个字段）与 DSH 的 `chat`、`summary` 系统提示词。
- 幂等保护不变：只补齐缺失或空白项，绝不覆盖管理员已写入的非空文案，且不改变已保存的模型 `provider`、`model`、`reasoningEffort` 与凭据。

### 2. 独立种子资产与严格失败隔离

- 在 `komari_bot/db/initial_data/` 下新增独立资产 `agent_prompts.yaml`，与 `decision_prompt.yaml` 物理分离；`seed_bootstrap` 新增 `--agent-seed-file`（默认指向 `agent_prompts.yaml`）与 `--agent-data-dir`（默认使用 `DATA_DIR`）。
- `agent_prompts.yaml` 执行与 `decision_prompt.yaml` 一致的严格封闭校验：顶层键恰为 `version`（非空字符串）与 `agent_prompts`（仅含 `chat`、`summary` 两个非空字符串键），拒绝重复键，并通过共享 `CONTENT_TEXT_BUDGET` 校验（其中 `CONTENT_TEXT_BUDGET` 长度约束已由 [ADR-0024](0024-remove-prompt-length-limits.md) 移除，改为仅校验非空白与合法 UTF-8）。
- PostgreSQL 判定初始化与 DSH 预设初始化各自独立解析、独立执行、互不连坐；任一路失败只向 stderr 输出对应的固定安全诊断（不含正文、路径、异常正文或回溯）且不阻断另一路或应用启动，取消与进程信号继续向上传播。

### 3. 通过短生命周期 `AgentHost` 走 DSH 官方控制面写入

- `seed_bootstrap` 的 DSH 初始化阶段拉起一个短生命周期的 `AgentHost`，通过既有的 `DshManagementClient`（`prompt.get` / `prompt.put`）完成读缺补写与写后读回校验，结束后立即关闭子进程。
- Python 不直接手改 `data/dsh/cordis.patch.yml`，保持 DSH 官方 `config-editor` 为唯一持久化写入器。
- 不向 DSH 私有组合挂载 `dsh-hmr`：正常部署链路在启服前完成离线初始化；运行中实例的提示词修改继续经由受鉴权的管理 API `PUT /api/v2/komari-agent/prompts/{chat|summary}` 触发本进程 `config-editor` 生效，避免外部磁盘监听绕过 `TaskMutationGate` 与管理鉴权审计。

## 排除的方案

- **在 `komari_agent` / `komari_decision` 插件 `on_startup` 钩子内自动播种**：与现有 System One 提示词初始化路径分裂，增加运行期启动耦合；统一收敛到 `seed_bootstrap` 可保持容器 `prestart` 与本地 CLI 语义一致。
- **Python 直接解析并回写 `data/dsh/cordis.patch.yml`**：绕过 `@deepseek-ai/dsh-config-editor` 与写后读回校验，且需在 Python 侧维护第二套含 `!!js` 标签兼容的 YAML patch 逻辑。
- **合并判定与 DSH 提示词到同一 YAML 文件**：破坏 `--decision-seed-file` 既有契约，且单文件损坏会导致 PostgreSQL 与 DSH 两路初始化同时失败。
- **挂载 `dsh-hmr` 监听 `cordis.patch.yml` 磁盘变动**：当前 `dsh/package.json` 最小白名单未安装 `@deepseek-ai/dsh-hmr`，且外部文件热加载会绕过 `TaskMutationGate` 的在途任务互斥保护以及管理 API 的鉴权与审计。
