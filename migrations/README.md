# 数据库迁移

数据库结构由 `nonebot-plugin-orm` 与 `migrations/` Alembic 版本链统一管理。版本链从 `0001` 基线出发，后续只追加向前迁移。应用运行时不再创建或修改表结构（除 `vector_sync` 按 ADR-0020 对托管向量列与向量索引做限定受控同步外）。

## 全新数据库（`v2.0.0` 基线 `0001` + 向前迁移）

配置 `SQLALCHEMY_DATABASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_URL`、`EMBEDDING_DIMENSION`（以及按需配置 `EMBEDDING_API_KEY`）后执行：

```bash
poetry run python -m komari_bot.db.orm_bootstrap upgrade head
poetry run python -m komari_bot.db.seed_bootstrap
poetry run python -m komari_bot.db.vector_sync
```

要点：

- `0001_v2_baseline.py`（`down_revision = None`）直接建出 `v2.0.0` 基线的全部现役表、索引、触发器、CHECK 约束，并写入全新库必需的初始群聊准入策略行、封禁缓存状态行与搜索索引版本行，不包含任何已退役历史表或列。
- `0002_remove_reply_fulfillment.py`（`down_revision = "0001"`）按 ADR-0026 退役回复履约：删除 `komari_chat_reply_fulfillment_commitments`、`komari_chat_reply_fulfillments`、`user_favorability_adjustment_ledger` 三张表，以及 `komari_chat_config` 上 8 个 `reply_fulfillment_*` 列与 CHECK 约束 `ck_komari_chat_config_reply_fulfillment_freshness`。`downgrade` 逐字重建 `0001` 的全部对象，可与 `0001` 干净往返。
- 容器会在 Gunicorn 启动前按 `upgrade head` → `seed_bootstrap` → `vector_sync` 顺序自动执行；迁移或向量同步失败时容器拒绝启动。
- 若需回滚干净空库用于重建测试，可执行 `poetry run python -m komari_bot.db.orm_bootstrap downgrade base`。

## 既有 `2.0.0-rc.1`（`0036`）内测库切标至新基线 `0001`

`0001` 已经整合原 `0001`–`0036` 最终态结构。已处于 `0036` 的开发或内测数据库不得重跑 `0001` 建表；完成备份并核对表结构与当前模型一致后，直接切换 Alembic 版本戳，随后再执行 `upgrade head` 应用 `0002`：

1. 备份数据库：

   ```bash
   pg_dump --format=custom --file=komari_bot_before_stamp_0001.dump "postgresql://user:pass@host:5432/komari_bot"
   ```

2. 核对当前版本确为 `0036`，并将 Alembic 版本标记切换为 `0001`：

   ```bash
   poetry run python -m komari_bot.db.orm_bootstrap current
   poetry run python -m komari_bot.db.orm_bootstrap stamp 0001
   ```

3. 切标后先应用向前迁移 `0002`，再校验结构与当前 SQLModel 元数据零漂移：

   ```bash
   poetry run python -m komari_bot.db.orm_bootstrap upgrade head
   poetry run python -m komari_bot.db.orm_bootstrap check
   ```

`stamp` 只写入 `alembic_version` 版本号，不执行任何 DDL；若切标前结构存在历史漂移，须先修正后再执行 `stamp 0001` 与后续的 `upgrade head` / `check`（`head` 现为 `0002`，跳过 `upgrade head` 直接 `check` 会因版本落后而失败）。

## `v1.3.2` 停机大更至 `v2.0.0`（离线业务数据搬运）

`v1.3.2` 未引入 Alembic，且与 `v2.0.0` 结构差异较大，不支持对旧库原地 `ALTER TABLE` 或直接 `upgrade head`。升级采用「新建目标库执行 `upgrade head` + 只读搬运源库核心业务数据」的离线方案，旧源库全程保持只读并保留作回滚备份：

1. **停止全部 `v1.3.2` 进程并新建目标空库**：准备全新目标 PostgreSQL 库，并在 `.env` / 环境变量中配置 `SQLALCHEMY_DATABASE_URL`（指向目标库）以及 `EMBEDDING_MODEL`、`EMBEDDING_API_URL`、`EMBEDDING_DIMENSION`（按需配置 `EMBEDDING_API_KEY`）。
2. **目标库执行基线建表与向前迁移**：

   ```bash
   poetry run python -m komari_bot.db.orm_bootstrap upgrade head
   ```

3. **预演离线业务数据搬运（默认 `--dry-run`，对源库严格只读、目标库零写入）**：

   ```bash
   poetry run python scripts/migrate_v1_3_2_to_v2.py \
       --source-dsn "postgresql://user:pass@host:5432/komari_bot_v132" \
       --target-dsn "postgresql://user:pass@host:5432/komari_bot_v2" \
       --dry-run
   ```

4. **确认预览计数无误后正式执行幂等搬运（`--apply`）**：

   ```bash
   poetry run python scripts/migrate_v1_3_2_to_v2.py \
       --source-dsn "postgresql://user:pass@host:5432/komari_bot_v132" \
       --target-dsn "postgresql://user:pass@host:5432/komari_bot_v2" \
       --apply
   ```

   说明：
   - 搬运范围覆盖 `user_favorability`、`komari_knowledge`（向量置空并推进序列）、`komari_user_bans`（及封禁缓存状态与通知 outbox）以及源库存在 `komari_help` 时的手工帮助条目（自动生成条目由启动扫描重建；源库缺少 `komari_help` 时平滑跳过）。
   - 脚本内置同库校验、目标 head（当前 `0002`）前置检查与主键/唯一约束幂等写入，可安全重跑且不输出凭据。
   - 旧 JSONB 插件配置（`komari_plugin_configs`）与旧 Prompt（`komari_prompt_configs`）**不自动搬运**；请在 `v2.0.0` 启动后通过 dotenv、DSH 管理 API（`/api/v2/komari-agent/...`）与动态配置接口（`/api/v2/komari-management-config/...`）重新配置。

5. **按需迁入旧长期记忆与旧角色名绑定**：
   - 旧数据库长期记忆（从 `v1.3.2` 源库导出并导入 Hindsight）继续使用独立脚本 `scripts/migrate_memory_to_hindsight.py`。
   - 若存有独立导出的旧版角色名绑定 JSON，可按需使用 `scripts/migrate_character_binding_to_pg.py` 导入新库。

6. **执行启动前初始化与向量同步**：

   ```bash
   poetry run python -m komari_bot.db.seed_bootstrap
   poetry run python -m komari_bot.db.vector_sync
   ```

   `vector_sync` 会自动按新 dotenv 嵌入模型与维度为迁入的知识条目与手工帮助条目补算全部向量并重建索引；完成后即可启动 `v2.0.0` 服务。

## 开发校验

```bash
poetry run python -m komari_bot.db.orm_bootstrap heads
poetry run python -m komari_bot.db.orm_bootstrap check
```

该命令用于检查 SQLAlchemy / SQLModel 元数据与迁移版本链 head 是否零漂移。特殊 raw SQL 对象（向量列、触发器、`CHECK` 约束等）由手写 revision 管理。
