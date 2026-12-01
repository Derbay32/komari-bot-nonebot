# 数据库迁移

数据库结构由 `nonebot-plugin-orm` 与 `migrations/` Alembic 单基线版本链统一管理。应用运行时不再创建或修改表结构（除 `vector_sync` 按 ADR-0020 对托管向量列与向量索引做限定受控同步外）。

## 全新数据库（`v2.0.0` 单基线 `0001`）

配置 `SQLALCHEMY_DATABASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_URL`、`EMBEDDING_DIMENSION`（以及按需配置 `EMBEDDING_API_KEY`）后执行：

```bash
poetry run python -m komari_bot.db.orm_bootstrap upgrade head
poetry run python -m komari_bot.db.seed_bootstrap
poetry run python -m komari_bot.db.vector_sync
```

要点：

- `0001_v2_baseline.py`（`down_revision = None`）直接建出当前版本的全部现役表、索引、触发器、CHECK 约束，并写入全新库必需的初始群聊准入策略行、封禁缓存状态行与搜索索引版本行，不包含任何已退役历史表或列。
- 容器会在 Gunicorn 启动前按 `upgrade head` → `seed_bootstrap` → `vector_sync` 顺序自动执行；迁移或向量同步失败时容器拒绝启动。
- 若需回滚干净空库用于重建测试，可执行 `poetry run python -m komari_bot.db.orm_bootstrap downgrade base`。

## 既有 `2.0.0-rc.1`（`0036`）内测库切标至新基线 `0001`

`0001` 已经整合原 `0001`–`0036` 最终态结构。已处于 `0036` 的开发或内测数据库不得重跑 `0001` 建表；完成备份并核对表结构与当前模型一致后，直接切换 Alembic 版本戳：

1. 备份数据库：

   ```bash
   pg_dump --format=custom --file=komari_bot_before_stamp_0001.dump "postgresql://user:pass@host:5432/komari_bot"
   ```

2. 核对当前版本确为 `0036`，并将 Alembic 版本标记切换为 `0001`：

   ```bash
   poetry run python -m komari_bot.db.orm_bootstrap current
   poetry run python -m komari_bot.db.orm_bootstrap stamp 0001
   ```

3. 校验结构与当前 SQLModel 元数据零漂移：

   ```bash
   poetry run python -m komari_bot.db.orm_bootstrap check
   ```

`stamp` 只写入 `alembic_version` 版本号，不执行任何 DDL；若切标前结构存在历史漂移，须先修正后再执行 `stamp 0001` 与 `check`。

## `v1.3.2` 停机大更至 `v2.0.0`（离线业务数据搬运）

`v1.3.2` 未引入 Alembic，且与 `v2.0.0` 结构差异较大，不支持对旧库原地 `ALTER TABLE` 或直接 `upgrade head`。升级采用「新建目标库执行 `0001` + 只读搬运源库核心业务数据」的离线方案（源库保持只读并保留作回滚备份）：

- 核心业务数据（好感度、知识库条目、全局封禁记录、手工帮助条目）使用独立离线搬运脚本 `scripts/migrate_v1_3_2_to_v2.py` 迁入新库。
- 旧长期记忆表使用既有 `scripts/migrate_memory_to_hindsight.py` 迁入 Hindsight。
- 旧角色名绑定 JSON 按需使用既有 `scripts/migrate_character_binding_to_pg.py` 导入。
- 旧 JSONB 插件配置与旧 Prompt 不自动搬运，请在 `v2.0.0` 启动后通过 dotenv、DSH 管理 API 与 v2 动态配置接口重新配置。

## 开发校验

```bash
poetry run python -m komari_bot.db.orm_bootstrap heads
poetry run python -m komari_bot.db.orm_bootstrap check
```

该命令用于检查 SQLAlchemy / SQLModel 元数据与单基线迁移版本链是否零漂移。特殊 raw SQL 对象（向量列、触发器、`CHECK` 约束等）由手写 revision 管理。
