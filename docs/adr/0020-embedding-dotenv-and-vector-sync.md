---
status: accepted
---

# Embedding 身份配置迁入 dotenv、退役 Rerank 与向量表启动自动同步

本记录确认 `embedding_provider` 的配置所有权分界、Rerank 能力退役、启动前托管向量同步及 `pgvectorscale` 高维索引策略。
本决策部分替代 [ADR-0004](0004-nonebot-orm-typed-config-migration.md) 中 `embedding_provider` 全量配置存库及“运行时绝不执行 DDL”的两项约束（仅对托管向量列与向量索引开放限定例外）。
代码实施、工单拆分与生产部署仍需单独授权。

确认日期：2026-12-01（Asia/Shanghai，UTC+8）。
核对基线：`dev`，`37ffadd420d46319bf1d2bf8a77fe5c2e7ac350f`。

## 背景

`komari_help` 与 `komari_knowledge` 的向量列维度在 Alembic 基线迁移 `0002` 时按环境变量 `EMBEDDING_DIMENSION`（未设时为 `512`）固定写入 PostgreSQL 表结构。
此前 `embedding_provider` 的模型与维度位于 PostgreSQL 动态配置表 `komari_embedding_provider_config`，操作者在管理后台修改 `embedding_dimension` 后不会联动修改业务表向量列，导致首次配置或后续切换模型重启即触发维度不匹配。
同时，`embedding_provider` 中的 Rerank 能力已无任何生产插件调用方（旧场景与旧记忆调用已在迁移 `0025`、`0030` 退役），且系统已引入 Hindsight 生态（支持 `pgvectorscale`），需要支持超过 `2000` 维（如 `4096` 维）的向量索引。

## 决策

### 1. 整体退役 Rerank 能力

删除 `embedding_provider` 中的 `RerankService`、`rerank()`、`is_rerank_enabled()`、`get_rerank_provider_fingerprint()` 及 `rerank_*` 全部配置项与响应校验代码。
`embedding_provider` 仅负责在线 Embedding 能力。

### 2. Embedding 配置双分界（dotenv + PostgreSQL）

模型身份与连接配置改为仅读取 NoneBot 原生 dotenv／进程环境变量，保留现有变量名语义：

- `EMBEDDING_MODEL`：必填，非空模型标识。
- `EMBEDDING_API_URL`：必填，合法 HTTP/HTTPS 的完整 embeddings 接口地址。
- `EMBEDDING_DIMENSION`：必填，`1..16000` 正整数（对齐 pgvector `vector` 列与 `pgvectorscale` DiskANN 上限）。
- `EMBEDDING_API_KEY`：选填，允许留空以兼容本地无需鉴权的 OpenAI 兼容服务（如 Ollama、vLLM）。

其余 6 项网络传输调优参数（`request_connect_timeout_seconds`、`request_read_timeout_seconds`、`request_total_timeout_seconds`、`request_retry_attempts`、`request_retry_backoff_seconds`、`response_max_bytes`）继续保留在 PostgreSQL 强类型表 `komari_embedding_provider_config`，仍由 `komari_management` 动态配置接口管理（保持 `restart` 生效语义）。

不保留 dotenv 与 PostgreSQL 的双读或回退。
`komari_help` 与 `komari_knowledge` 的独立非 NoneBot 运行模式同步改为直接读取 dotenv，不再读取已删除的数据库列。

### 3. 启动静态强拦截

`embedding_provider` 是核心必要依赖，缺失或非法配置禁止启动。
启动拦截仅执行静态配置校验（不向远端模型服务发起联网探测，避免上游瞬时波动阻断启动）：

- `EMBEDDING_MODEL`、`EMBEDDING_API_URL`、`EMBEDDING_DIMENSION` 缺失或非法时，在 `prestart.sh` 与 `embedding_provider` 启动阶段直接抛出异常中止进程，不吞错继续运行。

### 4. 向量表启动前自动同步（ADR-0004 限定例外）

保留 `embedding` 列在 `komari_knowledge` 与 `komari_help` 原表上，不拆分为独立向量表。
新增轻量元数据表 `komari_vector_index_state`，按表名（`komari_knowledge`、`komari_help`）记录当前已落地的 `embedding_model`、`embedding_dimension` 与 `index_kind`。

提供统一同步入口 `python -m komari_bot.db.vector_sync`（支持 `--dry-run`）：

- 容器启动链 `docker/prestart.sh` 严格按 `upgrade head` → `seed_bootstrap` → `vector_sync` 顺序执行；`vector_sync` 失败以非零码中止容器启动。
- `embedding_provider` 启动阶段以 PostgreSQL advisory lock 保护执行同一幂等同步逻辑作为兜底，兼容不经 Docker 的本地启动；同步失败同样中止启动。
- 同步无条件覆盖 `komari_knowledge` 与 `komari_help` 两张表，不受 `knowledge_enabled`、`help_enabled` 开关状态影响。

同步执行规则：

1. 状态表记录的 `(embedding_model, embedding_dimension, index_kind)` 与目标一致且实际 `pg_attribute` 列维度一致时，直接跳过（零 API 调用、零 DDL）。
2. 表内无业务记录、仅列维度或索引类型不一致时，直接调整 `embedding` 列与索引并写入状态表（零 API 调用）。
3. 表内存在记录且模型或维度发生变化时，先使用新配置发起单条探针请求校验接口可达且返回向量长度严格等于 `EMBEDDING_DIMENSION`，随后调用 `embed_batch` 分批算完全部记录的新向量（`komari_knowledge` 使用 `content`，`komari_help` 使用 `f"{title}\n{content}"`）；探针或任一批次计算失败时立即中止启动且不触碰原表数据。全部计算完成后，在单个事务内调整 `embedding` 列为 `VECTOR(target_dimension)`、写回全部新向量、重建对应索引并更新 `komari_vector_index_state`。

退役并删除旧离线脚本 `scripts/migrate_embeddings.py`，避免维护两套易漂移的重建实现。

### 5. `pgvectorscale` 高维索引策略

- `1 <= dimension <= 2000`：继续创建 pgvector 原生 HNSW 索引（`USING hnsw (embedding vector_cosine_ops)`）。
- `2001 <= dimension <= 16000`：查询 `pg_available_extensions` 检查 `vectorscale` 扩展是否可用；可用时执行 `CREATE EXTENSION IF NOT EXISTS vectorscale CASCADE` 并创建 `USING diskann (embedding vector_cosine_ops)` 索引；未安装 `vectorscale`（如普通 `pgvector/pgvector` 环境或 CI）时记录明确告警并跳过向量索引（退回顺序扫描，不阻塞启动）。

## 迁移后果

- 保持历史迁移 `0001`–`0035` 原样不动（含 `0002_typed_schema.py` 未设 `EMBEDDING_DIMENSION` 时按 `512` 建表的行为，确保既有集成测试与在跑数据库兼容）；是否在 `v2.0.0` 正式发版前整合压缩历史迁移链作为独立专项另行评估。
- 新增不可逆迁移 `0036`：
  1. 创建 `komari_vector_index_state`。
  2. 在删除旧列前读取 `komari_embedding_provider_config` 旧行及 `komari_knowledge`、`komari_help` 实际的 `pg_attribute` 列维度与索引类型；若旧配置维度与实际列维度一致则回填状态表（未换模型的存量库升级免除多余补算），若不一致或无旧行则不回填模型名，确保首次启动必触发自愈同步。
  3. 从 `komari_embedding_provider_config` 删除 `embedding_model`、`embedding_api_url`、`embedding_api_key`、`embedding_dimension` 及 5 个 `rerank_*` 列。
  4. 拒绝 `downgrade`，不自动导出旧密钥；操作者需在升级前于私有 dotenv 中配置 `EMBEDDING_*` 变量。

## 排除的方案

- **将 `embedding_provider` 全部字段迁入 dotenv 并删表**：用户明确需要保留 6 项网络调优参数在数据库中受管理接口维护，因此采用身份连接项走 dotenv、调优项留数据库的双分界。
- **在动态配置接口内保留 `embedding_dimension` 并拆分独立向量表**：配置源分散导致初始化与切换路径复杂，改为 dotenv 单源后无需拆分主表即可消除冷启动错位。
- **保留手动离线脚本 `scripts/migrate_embeddings.py` 处理后续换模型**：要求运维人工介入且历史上已漏掉 `komari_help` 与 `dimensions` 参数，改为启动前统一自动同步更可靠。
- **在本次任务内同步整合 `0001`–`0035` 历史迁移链**：会牵连约 40 个存量迁移/切换测试与现有 `0035` 数据库，超出本次问题范围，留待发版前单独评估。
