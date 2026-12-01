---
status: accepted
---

# 整合 v2.0 单基线迁移链、提供 v1.3.2 离线数据搬运并清理历史切换资产

本记录确认在 `v2.0.0` 正式发版前，将未发布的 `0001`–`0036` Alembic 迁移链整合为单一最终态基线 `0001`，明确 `v1.3.2` 离线大更迁移路径，并清理只服务于中间演进过程的切换工具、旧脚本与步进迁移测试。
本决策部分替代 [ADR-0004](0004-nonebot-orm-typed-config-migration.md) 的多步迁移演进链与旧 JSONB 配置迁移脚本约定，并终止 [ADR-0012](0012-unified-group-admission.md) 中的 `0001_fresh_marker` 与 `0010`–`0013` 群准入切换迁移链及离线 cutover CLI（[ADR-0012](0012-unified-group-admission.md) 的运行时统一群准入模型与共享策略规范化模块保持不变）。
代码实施、工单拆分与生产部署仍需单独授权。

确认日期：2026-12-01（Asia/Shanghai，UTC+8）。
核对基线：`dev`，`9f02b50ab8a406153273b7fdd743831bfceaf23b`。

## 背景

`v1.3.2` 尚未引入 `nonebot-plugin-orm` 与 Alembic，`0001`–`0036` 全部产生于 `v2.0.0-rc.1` 迭代期间，至今尚未发布任何 `v2.0.0` 正式版本。
当前迁移链累积了 36 个脚本（约 6800 行）以及大量中间步进测试与 cutover 切换测试（约 22000 行）：前半段建出的旧场景四表、旧记忆四层表、Agent Run 表、旧管理配置表、旧聊天／总结 Prompt 表及 Rerank 列，在 `0013`–`0036` 中又被逐一删除。
同时，经 TSK-232 调整后的 `0001_fresh_marker` 与 `0002_typed_schema` 已不再支持对 `v1.3.2` 数据库直接执行原地 `upgrade head`。在 `v2.0.0` 正式发布前将迁移链收束为单一干净基线，可以大幅降低维护负担与 CI 耗时。

## 决策

### 1. 单一最终态 `v2.0` 基线迁移（`0001`）

删除 `0001_fresh_marker.py` 与 `0002`–`0036` 全部历史迁移脚本，以唯一一条 `0001_v2_baseline.py`（`down_revision = None`）作为 `v2.0.0` 起步基线：

- 直接建出当前 `0036` 最终态仍在使用的全部 PostgreSQL 表、索引、触发器与 CHECK 约束（包含所有现役 SQLModel 配置／Prompt／业务关系表，以及 `komari_knowledge`、`komari_help`、`komari_help_scan_leases`、`komari_search_index_versions`、`komari_vector_index_state` 等特殊 DDL 表）。
- 直接在 `0001` 中初始化全新库必需的初始群准入策略行，不再使用 `0001_fresh_marker` 的会话 GUC 标记技巧。
- 不再创建任何已退役的历史表或历史列（旧 JSONB 配置表、旧场景四表、旧记忆四层表、Agent Run 表、旧管理配置表、旧聊天／总结 Prompt 表及 Rerank 列）。
- 全新数据库执行 `orm_bootstrap upgrade head` 后，`orm_bootstrap check` 必须零漂移；随后容器 prestart 仍按 `upgrade head` → `seed_bootstrap` → `vector_sync` 顺序运行。

### 2. `v1.3.2` 离线大更与 `0036` 内测库切标路径

`v2.0.0` 作为大版本停机升级，不再维护从 `v1.3.2` 原地执行 `ALTER TABLE` 的复杂迁表脚本，统一采用「新库建基线 + 离线搬运业务数据」方式：

- 提供独立离线搬运脚本（支持 `--dry-run`，不修改源库）：运维先对全新目标库执行 `0001` 建表，再由脚本从 `v1.3.2` 源库只读搬运核心业务数据至目标库，覆盖好感度（`user_favorability`）、知识条目（`komari_knowledge`）、封禁记录（`komari_user_bans`）与手动帮助条目（`komari_help`，若源库存在）；源库保持原样作为回滚备份。
- 不自动搬运已大幅改版的旧 JSONB 插件配置与旧 Prompt（由操作者通过新 dotenv、DSH 管理接口与动态配置接口按 `v2.0` 规范重新配置）。
- 旧长期记忆继续使用现有独立脚本 `scripts/migrate_memory_to_hindsight.py` 迁入 Hindsight；旧角色名绑定 JSON 继续按需使用 `scripts/migrate_character_binding_to_pg.py` 导入。
- 已运行在 `dev` / `2.0.0-rc.1`（处于 `0036`）的既有内测或开发库，在核对表结构与新 `0001` 等价后，执行一次 `orm_bootstrap stamp 0001` 即可平滑切换至新基线。

### 3. 退役中间切换工具与过时脚本

- 删除只服务于 `0010`–`0013` 群准入切换的 `komari_bot/cutover/` 包与整个 `tests/cutover/` 目录；保留运行时仍在使用的共享策略规范化模块 `komari_bot/admission_policy.py` 与 `group_admission` 运行时测试。
- 删除已彻底过时的 3 个旧配置迁移脚本：`scripts/migrate_json_config_to_pg.py`、`scripts/migrate_search_config_v2.py`、`scripts/migrate_legacy_config_to_typed_tables.py`。

### 4. 历史迁移测试清理与基线验收边界

- 删除 `tests/db/` 中专测 `0002`–`0036` 中间步进升级、降级和退场的历史测试文件，以及历史测试辅助文件中写死旧迁移编号的断言。
- 保留全部运行时数据库基础设施测试（ORM 配置、共享连接适配、pgvector 维度校验、离线向量 schema 渲染、`vector_sync`、版本化关键词索引、SQL LIKE 工具、判定 Prompt 初始化与手工 SQL 默认值校验）。
- 保留并精简基线迁移测试：在真实 PostgreSQL 隔离库上验证全新库经 `0001` 一次 `upgrade head` 到达单一 head、`orm_bootstrap check` 零漂移、关键索引／触发器／CHECK 约束与初始群准入行完整到位、无已退役表与列残留，以及离线 `v1.3.2` 数据搬运脚本的端到端校验（含 `--dry-run` 与幂等性）。

### 5. 文档同步

精简 `migrations/README.md` 与 `AGENTS.md`，移除已退役的 `0002`–`0036` 历史升级与回滚矩阵章节，替换为单基线 `0001`、`v1.3.2` 离线搬运步骤与 `0036` 内测库 `stamp 0001` 指引。

## 排除的方案

- **保留 `0001`–`0036` 完整历史链发布 `v2.0.0`**：所有 36 条迁移均未经过正式发版，保留大量先建后删的死 DDL 与两万余行步进测试会持续拖累维护与 CI。
- **在 `v1.3.2` 旧库上原地执行 `ALTER TABLE` 改表再 `stamp 0001`**：旧库结构差异多、原地变更风险高且回滚依赖整库恢复，不如新库跑 `0001` 加只读数据搬运安全简洁。
- **保留 `0001_fresh_marker` 加 `0002_v2_baseline` 两段结构**：不再需要 GUC `fresh_install` 区分新库与旧库原地升级，合并为单条 `0001` 更直接。
