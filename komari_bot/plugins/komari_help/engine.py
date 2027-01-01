"""Komari Help 帮助文档核心引擎。

本模块只是共享混合检索存储深模块
（:mod:`komari_bot.db.hybrid_retrieval`）之上的薄领域适配器：

- 初始化、向量维度核对、版本化关键词索引、查询预算与改写、两层混合检索、
  ``limit <= 0`` 早退、查询前准入回调、分页列表与 ``xmin::text`` 安全更新全部
  由共享模块承接；
- 本模块只保留帮助库专属的表级描述（表名、投影、排序、分词匹配、编码文本、
  可更新列）、插件元数据扫描租约与 ``is_auto_generated`` 同步等帮助领域操作。

运行期依赖（连接池、向量化适配器、配置读取器、期望维度读取器）一律由插件
入口或 :func:`create_standalone_help_engine` 显式注入：本模块不再探测
``sys.modules``，也不深导入配置管理插件的内部存储模块。
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Final, cast

from komari_bot.db.hybrid_retrieval import (
    UNSET,
    HybridRetrievalDescriptor,
    HybridRetrievalStore,
    UpdateField,
)
from komari_bot.db.orm_connection import get_shared_orm_connection_pool
from komari_bot.db.sql_like_utils import escape_like_pattern
from komari_bot.llm.content_budget import (
    CONTENT_TEXT_BUDGET,
    IDENTIFIER_TEXT_BUDGET,
    NOTES_TEXT_BUDGET,
    QUERY_TEXT_BUDGET,
    TITLE_TEXT_BUDGET,
    normalize_keywords,
    normalize_optional_text,
    normalize_required_text,
    validate_text_budget,
)

from .config_schema import DynamicConfigSchema
from .models import HelpCategory, HelpEntry, HelpSearchResult

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from komari_bot.db.versioned_keyword_index import KeywordIndexEntries

__all__ = [
    "HELP_RETRIEVAL_DESCRIPTOR",
    "UNSET",
    "HelpEngine",
    "configure_config_reader",
    "create_standalone_help_engine",
    "get_config",
    "get_disabled_auto_help_plugins",
    "get_engine",
    "initialize_engine",
]


class PluginState:
    """存放插件全局运行状态的容器。"""

    def __init__(self) -> None:
        self.engine: HelpEngine | None = None
        # 共享层与本模块统一使用标准库 logging：NoneBot 已经把 stdlib 日志
        # 重定向到 loguru，因此既保持无框架依赖又沿用既有日志出口。
        self.logger: logging.Logger = logging.getLogger("komari_help")
        self.config_reader: Callable[[], DynamicConfigSchema] | None = None


# 初始化全局状态单例
state = PluginState()


def configure_config_reader(reader: Callable[[], DynamicConfigSchema]) -> None:
    """由插件入口显式注入进程级配置读取器（ADR-0020：不做框架探测）。

    独立非 NoneBot 运行期由 :func:`create_standalone_help_engine` 直接接收配置
    对象，不需要装配本读取器。
    """
    state.config_reader = reader


def get_config() -> DynamicConfigSchema:
    """读取当前帮助插件配置（读取器由插件入口显式注入）。"""
    reader = state.config_reader
    if reader is None:
        msg = "帮助插件配置读取器尚未注入；请通过插件入口或显式工厂装配"
        raise RuntimeError(msg)
    return reader()


def _select_disabled_auto_help_plugins(config: DynamicConfigSchema) -> set[str]:
    raw_value = getattr(config, "disabled_auto_help_plugins", [])
    if not isinstance(raw_value, list):
        return set()
    return {str(plugin_name) for plugin_name in raw_value if str(plugin_name).strip()}


def get_disabled_auto_help_plugins() -> set[str]:
    """读取被排除在自动扫描之外的插件名集合。"""
    return _select_disabled_auto_help_plugins(get_config())


HELP_SCAN_LEASE_NAME: Final[str] = "plugin_metadata"
HELP_SCAN_LEASE_SECONDS_MIN: Final[int] = 10
HELP_SCAN_LEASE_SECONDS_MAX: Final[int] = 3600
HELP_UPDATE_MAX_RETRIES: Final[int] = 5


def _tokenize(text: str) -> list[str]:
    """按 ``/`` 与 ``-`` 切分帮助文本，保留整体与拆分后的 token。"""
    cleaned = text.strip().lower()
    if not cleaned:
        return []
    parts = {cleaned}
    for chunk in cleaned.replace("/", " ").replace("-", " ").split():
        stripped = chunk.strip()
        if stripped:
            parts.add(stripped)
    return sorted(parts)


async def _load_keyword_index_entries(conn: Any) -> dict[str, set[int]]:
    """从同一数据库快照加载帮助关键词映射（索引全部行）。

    自动生成的帮助条目常常没有 ``keywords``，标题与插件名同样必须进入
    索引，因此这里不做任何数组长度过滤。
    """
    rows = await conn.fetch(
        """
        SELECT id, title, plugin_name, keywords
        FROM komari_help
        """
    )
    entries: dict[str, set[int]] = defaultdict(set)
    for row in rows:
        help_id = int(row["id"])
        pieces = [
            *list(row.get("keywords") or []),
            str(row.get("title") or ""),
            str(row.get("plugin_name") or ""),
        ]
        for piece in pieces:
            for token in _tokenize(piece):
                entries[token].add(help_id)
    return entries


def _match_keyword_entries(entries: KeywordIndexEntries, query: str) -> set[int]:
    """第一层匹配：查询 token 精确命中索引 token，或是索引 token 的子串。"""
    query_tokens = _tokenize(query)
    matched_ids: set[int] = set()
    for token in query_tokens:
        matched_ids.update(entries.get(token, frozenset()))
        for indexed_token, help_ids in entries.items():
            if token and token in indexed_token:
                matched_ids.update(help_ids)
    return matched_ids


def _build_search_result(
    row: Mapping[str, Any],
    source: str,
) -> HelpSearchResult:
    """把数据库行映射为帮助检索结果。"""
    return HelpSearchResult(
        id=int(row["id"]),
        category=row["category"],
        plugin_name=row.get("plugin_name"),
        title=str(row["title"]),
        content=str(row["content"]),
        similarity=1.0 if source == "keyword" else float(row["similarity"]),
        source="keyword" if source == "keyword" else "vector",
    )


def _build_help_entry(row: Mapping[str, Any]) -> HelpEntry:
    """把数据库记录转换为帮助条目模型。"""
    return HelpEntry(
        id=int(row["id"]),
        category=row["category"],
        plugin_name=row.get("plugin_name"),
        keywords=list(row.get("keywords") or []),
        title=str(row["title"]),
        content=str(row["content"]),
        notes=row.get("notes"),
        is_auto_generated=bool(row.get("is_auto_generated", False)),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _build_list_filter(
    query: str | None,
    category: object | None,
) -> tuple[str, list[object]]:
    """构造帮助列表过滤条件（标题/正文/插件名/关键词 + 分类）。"""
    conditions: list[str] = []
    params: list[object] = []
    param_idx = 1

    if query is not None:
        keyword = query.strip()
        if keyword:
            validate_text_budget(
                keyword,
                label="列表查询文本",
                budget=QUERY_TEXT_BUDGET,
            )
            pattern = f"%{escape_like_pattern(keyword)}%"
            conditions.append(
                f"""
                    (
                        title ILIKE ${param_idx} ESCAPE '\\'
                        OR content ILIKE ${param_idx} ESCAPE '\\'
                        OR COALESCE(plugin_name, '') ILIKE ${param_idx} ESCAPE '\\'
                        OR EXISTS (
                            SELECT 1
                            FROM unnest(COALESCE(keywords, ARRAY[]::text[])) AS keyword
                            WHERE keyword ILIKE ${param_idx} ESCAPE '\\'
                        )
                    )
                    """
            )
            params.append(pattern)
            param_idx += 1

    if category is not None:
        conditions.append(f"category = ${param_idx}")
        params.append(category)
        param_idx += 1

    if not conditions:
        return ("", params)
    return (f"WHERE {' AND '.join(conditions)}", params)


def _normalize_update_title(value: object) -> object:
    assert isinstance(value, str), "title 更新值必须是字符串"
    return normalize_required_text(
        value,
        label="帮助标题",
        budget=TITLE_TEXT_BUDGET,
    )


def _normalize_update_content(value: object) -> object:
    assert isinstance(value, str), "content 更新值必须是字符串"
    return normalize_required_text(
        value,
        label="帮助内容",
        budget=CONTENT_TEXT_BUDGET,
    )


def _normalize_update_keywords(value: object) -> object:
    assert isinstance(value, list), "keywords 更新值必须是字符串列表"
    return normalize_keywords(value, require_nonempty=False)


def _normalize_update_category(value: object) -> object:
    assert isinstance(value, str), "category 更新值必须是字符串"
    return cast("HelpCategory", value)


def _normalize_update_plugin_name(value: object) -> object:
    assert value is None or isinstance(value, str), "plugin_name 更新值必须是字符串或 None"
    return normalize_optional_text(
        value,
        label="插件名",
        budget=IDENTIFIER_TEXT_BUDGET,
    )


def _normalize_update_notes(value: object) -> object:
    assert value is None or isinstance(value, str), "notes 更新值必须是字符串或 None"
    return normalize_optional_text(
        value,
        label="备注",
        budget=NOTES_TEXT_BUDGET,
    )


HELP_RETRIEVAL_DESCRIPTOR: Final[HybridRetrievalDescriptor] = HybridRetrievalDescriptor(
    table_name="komari_help",
    index_name="komari_help",
    dimension_label="KomariHelp",
    keyword_entries_loader=_load_keyword_index_entries,
    keyword_matcher=_match_keyword_entries,
    hit_projection="id, category, plugin_name, title, content",
    hit_order_clause="ORDER BY created_at DESC",
    build_hit=_build_search_result,
    list_projection=(
        "id, category, plugin_name, keywords, title, content, notes, "
        "is_auto_generated, created_at, updated_at"
    ),
    build_list_entry=_build_help_entry,
    build_list_filter=_build_list_filter,
    update_fields=(
        UpdateField(
            column="title",
            normalize=_normalize_update_title,
            reembed=True,
        ),
        UpdateField(
            column="content",
            normalize=_normalize_update_content,
            reembed=True,
        ),
        UpdateField(
            column="keywords",
            normalize=_normalize_update_keywords,
        ),
        UpdateField(
            column="category",
            normalize=_normalize_update_category,
        ),
        UpdateField(
            column="plugin_name",
            normalize=_normalize_update_plugin_name,
        ),
        UpdateField(
            column="notes",
            normalize=_normalize_update_notes,
        ),
    ),
    build_update_embedding_text=lambda row: f"{row['title']}\n{row['content']}",
    update_conflict_message="帮助条目被并发修改次数过多，请稍后重试",
    max_update_attempts=HELP_UPDATE_MAX_RETRIES,
)


class HelpEngine:
    """帮助文档检索与管理引擎（共享混合检索存储的领域适配器）。"""

    def __init__(
        self,
        *,
        store: HybridRetrievalStore,
        embedding_service: Any = None,
        config_reader: Callable[[], DynamicConfigSchema] | None = None,
    ) -> None:
        """装配帮助引擎。

        Args:
            store: 已注入连接池、向量化适配器与配置读取器的共享检索存储。
            embedding_service: 独立运行模式下本引擎负责关闭的嵌入服务；
                NoneBot 运行期由插件注入全局适配器，此处为 ``None``。
            config_reader: 帮助领域配置读取器（扫描排除名单）；缺省回落到
                由插件入口注入的进程级读取器。
        """
        self._store = store
        self._embedding_service = embedding_service
        self._config_reader = config_reader

    @property
    def embedding_service(self) -> Any:
        """本引擎负责关闭的独立嵌入服务（NoneBot 运行期为 ``None``）。"""
        return self._embedding_service

    def _read_config(self) -> DynamicConfigSchema:
        if self._config_reader is not None:
            return self._config_reader()
        return get_config()

    async def initialize(self) -> None:
        """单飞初始化共享检索存储。"""
        await self._store.initialize()

    async def close(self) -> None:
        """关闭自有嵌入服务并重置共享检索存储的就绪状态。"""
        errors: list[BaseException] = []

        if self._embedding_service is not None:
            try:
                await self._embedding_service.cleanup()
                state.logger.info("[Komari Help] 独立嵌入服务已关闭")
            except Exception as exc:
                errors.append(exc)
                state.logger.exception("[Komari Help] 关闭独立嵌入服务失败")
            finally:
                self._embedding_service = None

        try:
            await self._store.close()
        except Exception as exc:
            errors.append(exc)
            state.logger.exception("[Komari Help] 关闭检索存储失败")

        if state.engine is self:
            state.engine = None

        if errors:
            raise errors[0]

    async def rebuild_keyword_index(self) -> None:
        """公开的索引重建入口，避免扫描器依赖引擎私有实现。"""
        await self._store.rebuild_keyword_index()

    @staticmethod
    def _validate_scan_lease(owner_token: str, lease_seconds: int) -> str:
        normalized_owner = owner_token.strip()
        if not normalized_owner:
            message = "扫描租约 owner_token 不能为空"
            raise ValueError(message)
        validate_text_budget(
            normalized_owner,
            label="扫描租约 owner_token",
            budget=IDENTIFIER_TEXT_BUDGET,
        )
        if not (
            HELP_SCAN_LEASE_SECONDS_MIN
            <= lease_seconds
            <= HELP_SCAN_LEASE_SECONDS_MAX
        ):
            message = (
                "扫描租约时长必须在 "
                f"{HELP_SCAN_LEASE_SECONDS_MIN} 到 {HELP_SCAN_LEASE_SECONDS_MAX} 秒之间"
            )
            raise ValueError(message)
        return normalized_owner

    async def acquire_scan_lease(
        self,
        owner_token: str,
        *,
        lease_seconds: int,
    ) -> bool:
        """跨 worker 原子抢占插件元数据扫描租约。"""
        normalized_owner = self._validate_scan_lease(owner_token, lease_seconds)
        pool = self._store.pool
        async with pool.acquire() as conn:
            claimed_owner = await conn.fetchval(
                """
                INSERT INTO komari_help_scan_leases (
                    lease_name,
                    owner_token,
                    lease_expires_at,
                    updated_at
                )
                VALUES (
                    $1,
                    $2,
                    CURRENT_TIMESTAMP + ($3::double precision * INTERVAL '1 second'),
                    CURRENT_TIMESTAMP
                )
                ON CONFLICT (lease_name) DO UPDATE
                SET owner_token = EXCLUDED.owner_token,
                    lease_expires_at = EXCLUDED.lease_expires_at,
                    updated_at = CURRENT_TIMESTAMP
                WHERE komari_help_scan_leases.lease_expires_at <= CURRENT_TIMESTAMP
                   OR komari_help_scan_leases.owner_token = EXCLUDED.owner_token
                RETURNING owner_token
                """,
                HELP_SCAN_LEASE_NAME,
                normalized_owner,
                lease_seconds,
            )
        return claimed_owner == normalized_owner

    async def renew_scan_lease(
        self,
        owner_token: str,
        *,
        lease_seconds: int,
    ) -> bool:
        """仅允许当前且尚未过期的 owner 续租扫描任务。"""
        normalized_owner = self._validate_scan_lease(owner_token, lease_seconds)
        pool = self._store.pool
        async with pool.acquire() as conn:
            renewed_owner = await conn.fetchval(
                """
                UPDATE komari_help_scan_leases
                SET lease_expires_at = (
                        CURRENT_TIMESTAMP
                        + ($3::double precision * INTERVAL '1 second')
                    ),
                    updated_at = CURRENT_TIMESTAMP
                WHERE lease_name = $1
                  AND owner_token = $2
                  AND lease_expires_at > CURRENT_TIMESTAMP
                RETURNING owner_token
                """,
                HELP_SCAN_LEASE_NAME,
                normalized_owner,
                lease_seconds,
            )
        return renewed_owner == normalized_owner

    async def release_scan_lease(self, owner_token: str) -> None:
        """幂等释放属于当前 owner 的扫描租约。"""
        normalized_owner = owner_token.strip()
        if not normalized_owner:
            return
        try:
            pool = self._store.pool
        except RuntimeError:
            # 检索存储尚未初始化：没有本 worker 持有的租约可释放。
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                DELETE FROM komari_help_scan_leases
                WHERE lease_name = $1
                  AND owner_token = $2
                """,
                HELP_SCAN_LEASE_NAME,
                normalized_owner,
            )

    async def search(
        self,
        query: str,
        limit: int | None = None,
        query_vec: list[float] | None = None,
        *,
        embedding_guard: Callable[[], bool] | None = None,
        raw_query: bool = False,
    ) -> list[HelpSearchResult]:
        """混合检索：关键词层优先，向量层在剩余预算内补漏。"""
        return await self._store.search(
            query,
            limit,
            query_vec,
            embedding_guard=embedding_guard,
            raw_query=raw_query,
        )

    async def search_by_keyword(self, keyword: str) -> list[HelpSearchResult]:
        """按关键词精确查询帮助。"""
        return await self._store.search_by_keyword(keyword)

    async def add_help(
        self,
        title: str,
        content: str,
        keywords: list[str],
        category: HelpCategory = "other",
        plugin_name: str | None = None,
        notes: str | None = None,
        *,
        is_auto_generated: bool = False,
    ) -> int:
        """新增帮助条目。

        预算校验先于任何数据库与外部向量化访问；向量化发生在释放数据库
        连接之后。
        """
        pool = self._store.pool
        title = normalize_required_text(
            title,
            label="帮助标题",
            budget=TITLE_TEXT_BUDGET,
        )
        content = normalize_required_text(
            content,
            label="帮助内容",
            budget=CONTENT_TEXT_BUDGET,
        )
        keywords = normalize_keywords(keywords, require_nonempty=False)
        plugin_name = normalize_optional_text(
            plugin_name,
            label="插件名",
            budget=IDENTIFIER_TEXT_BUDGET,
        )
        notes = normalize_optional_text(
            notes,
            label="备注",
            budget=NOTES_TEXT_BUDGET,
        )
        embedding = await self._store.embed_text(f"{title}\n{content}")
        async with pool.acquire() as conn:
            help_id = await conn.fetchval(
                """
                INSERT INTO komari_help (
                    title, content, keywords, category, plugin_name, notes, is_auto_generated, embedding
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                RETURNING id
                """,
                title,
                content,
                keywords,
                category,
                plugin_name,
                notes,
                is_auto_generated,
                str(embedding),
            )
        await self._store.rebuild_keyword_index()
        return int(help_id)

    async def sync_auto_generated_help(
        self,
        *,
        plugin_name: str,
        title: str,
        content: str,
        keywords: list[str],
        category: HelpCategory = "feature",
        notes: str | None = None,
        rebuild_index: bool = True,
    ) -> bool:
        """同步插件元数据生成的帮助条目（人工条目永不覆盖）。"""
        if plugin_name in _select_disabled_auto_help_plugins(self._read_config()):
            return False

        pool = self._store.pool

        plugin_name = normalize_required_text(
            plugin_name,
            label="插件名",
            budget=IDENTIFIER_TEXT_BUDGET,
        )
        title = normalize_required_text(
            title,
            label="帮助标题",
            budget=TITLE_TEXT_BUDGET,
        )
        content = normalize_required_text(
            content,
            label="帮助内容",
            budget=CONTENT_TEXT_BUDGET,
        )
        keywords = normalize_keywords(keywords, require_nonempty=False)
        notes = normalize_optional_text(
            notes,
            label="备注",
            budget=NOTES_TEXT_BUDGET,
        )

        async with pool.acquire() as conn:
            existing_row = await conn.fetchrow(
                """
                SELECT
                    id,
                    is_auto_generated,
                    category,
                    title,
                    content,
                    keywords,
                    notes
                FROM komari_help
                WHERE plugin_name = $1
                ORDER BY is_auto_generated ASC, id ASC
                LIMIT 1
                """,
                plugin_name,
            )

        if existing_row is not None and not bool(existing_row["is_auto_generated"]):
            return False

        if existing_row is not None:
            existing_keywords = set(existing_row["keywords"] or [])
            new_keywords = set(keywords)
            if (
                str(existing_row["category"] or "other") == category
                and str(existing_row["title"] or "") == title
                and str(existing_row["content"] or "") == content
                and existing_keywords == new_keywords
                and existing_row["notes"] == notes
            ):
                return False

        # 外部 embedding 调用不能占用 PostgreSQL 连接；写回由部分唯一索引和
        # UPSERT 保证多个 worker 即使同时到达也只保留一条自动帮助。
        embedding = await self._store.embed_text(f"{title}\n{content}")
        async with pool.acquire() as conn:
            changed_id = await conn.fetchval(
                """
                INSERT INTO komari_help (
                    category,
                    plugin_name,
                    keywords,
                    title,
                    content,
                    notes,
                    is_auto_generated,
                    embedding
                )
                SELECT $1, $2, $3, $4, $5, $6, TRUE, $7
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM komari_help
                    WHERE plugin_name = $2
                      AND is_auto_generated = FALSE
                )
                ON CONFLICT (plugin_name)
                WHERE is_auto_generated = TRUE
                  AND plugin_name IS NOT NULL
                DO UPDATE
                SET category = EXCLUDED.category,
                    keywords = EXCLUDED.keywords,
                    title = EXCLUDED.title,
                    content = EXCLUDED.content,
                    notes = EXCLUDED.notes,
                    embedding = EXCLUDED.embedding,
                    updated_at = CURRENT_TIMESTAMP
                WHERE (
                    komari_help.category,
                    komari_help.keywords,
                    komari_help.title,
                    komari_help.content,
                    komari_help.notes
                ) IS DISTINCT FROM (
                    EXCLUDED.category,
                    EXCLUDED.keywords,
                    EXCLUDED.title,
                    EXCLUDED.content,
                    EXCLUDED.notes
                )
                RETURNING id
                """,
                category,
                plugin_name,
                keywords,
                title,
                content,
                notes,
                str(embedding),
            )
        if changed_id is None:
            return False
        if rebuild_index:
            await self._store.rebuild_keyword_index()
        return True

    async def get_help(self, hid: int) -> HelpEntry | None:
        """按 ID 获取单条帮助条目。"""
        async with self._store.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT id, category, plugin_name, keywords, title, content, notes,
                       is_auto_generated, created_at, updated_at
                FROM komari_help
                WHERE id = $1
                """,
                hid,
            )
        if row is None:
            return None
        return _build_help_entry(dict(row))

    async def list_help(
        self,
        *,
        limit: int,
        offset: int,
        query: str | None = None,
        category: HelpCategory | None = None,
    ) -> tuple[list[HelpEntry], int]:
        """分页获取帮助列表，并支持标题/正文/插件名/关键词过滤。"""
        return await self._store.list_page(
            limit=limit,
            offset=offset,
            query=query,
            category=category,
        )

    async def delete_auto_generated_help_by_plugins(
        self,
        plugin_names: set[str],
        *,
        rebuild_index: bool = True,
    ) -> int:
        """删除指定插件自动生成的帮助条目，返回删除条数。"""
        normalized_plugin_names = {
            plugin_name.strip() for plugin_name in plugin_names if plugin_name.strip()
        }
        if not normalized_plugin_names:
            return 0
        pool = self._store.pool

        async with pool.acquire() as conn:
            result = await conn.execute(
                """
                DELETE FROM komari_help
                WHERE plugin_name = ANY($1::text[])
                  AND is_auto_generated = TRUE
                """,
                sorted(normalized_plugin_names),
            )

        deleted_count = int(str(result).split()[-1]) if result else 0
        if deleted_count > 0 and rebuild_index:
            await self._store.rebuild_keyword_index()
        return deleted_count

    async def delete_help(self, hid: int) -> bool:
        """删除帮助条目。"""
        pool = self._store.pool
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT id FROM komari_help WHERE id = $1", hid)
            if row is None:
                return False
            await conn.execute("DELETE FROM komari_help WHERE id = $1", hid)
        await self._store.rebuild_keyword_index()
        return True

    async def update_help(
        self,
        hid: int,
        *,
        title: str | object = UNSET,
        content: str | object = UNSET,
        keywords: list[str] | object = UNSET,
        category: HelpCategory | object = UNSET,
        plugin_name: str | None | object = UNSET,
        notes: str | None | object = UNSET,
    ) -> bool:
        """更新帮助条目。

        共享模块先读快照并释放数据库连接，再执行外部向量化，最后按
        ``xmin::text`` 乐观并发提交；并发冲突自动重试，次数耗尽抛错。
        """
        return await self._store.update_row(
            hid,
            title=title,
            content=content,
            keywords=keywords,
            category=category,
            plugin_name=plugin_name,
            notes=notes,
        )


def get_engine() -> HelpEngine | None:
    """获取全局引擎实例。"""
    return state.engine


async def create_standalone_help_engine(
    *,
    pool: Any = None,
    config: DynamicConfigSchema | None = None,
    embedding_service: Any = None,
    logger: logging.Logger | None = None,
) -> HelpEngine:
    """ADR-0020 显式独立（非 NoneBot）构造工厂。

    调用方显式传入连接池、配置对象与/或独立嵌入服务，本工厂不做任何框架
    探测；缺省使用共享 ORM 连接池、Schema 默认配置与 dotenv 构造的独立
    嵌入服务。
    """
    resolved_pool = pool if pool is not None else get_shared_orm_connection_pool()
    resolved_config = config if config is not None else DynamicConfigSchema()
    resolved_logger = logger or state.logger

    service = embedding_service
    if service is None:
        from komari_bot.plugins.embedding_provider import (
            create_standalone_embedding_service,
        )

        service = await create_standalone_embedding_service(
            "Komari Help",
            pool=resolved_pool,
        )

    store = HybridRetrievalStore(
        descriptor=HELP_RETRIEVAL_DESCRIPTOR,
        pool=resolved_pool,
        embed=service.embed,
        config_reader=lambda: resolved_config,
        expected_dimension_reader=lambda: int(service.config.embedding_dimension),
        logger=resolved_logger,
    )
    return HelpEngine(
        store=store,
        embedding_service=service,
        config_reader=lambda: resolved_config,
    )


async def initialize_engine(
    build_engine: Callable[[], HelpEngine],
) -> HelpEngine:
    """在全局单飞锁内构造并初始化全局引擎实例。

    构造方式由插件入口显式注入（NoneBot 运行期用全局服务，独立运行期用
    :func:`create_standalone_help_engine`），引擎模块不再读取任何模块级
    全局依赖；初始化失败不保留半成品实例。

    Returns:
        引擎实例
    """
    async with _get_engine_initialize_lock():
        if state.engine is None:
            engine = build_engine()
            try:
                await engine.initialize()
            except Exception:
                await _discard_failed_engine(engine)
                raise
            state.engine = engine

    return state.engine


async def _discard_failed_engine(engine: HelpEngine) -> None:
    """初始化失败时尽力清理半成品引擎，且不覆盖原始异常。"""
    try:
        await engine.close()
    except Exception:
        state.logger.exception("[Komari Help] 初始化失败后的清理失败")


_engine_initialize_lock: asyncio.Lock | None = None
_engine_initialize_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_engine_initialize_lock() -> asyncio.Lock:
    """获取绑定当前事件循环的全局初始化锁。"""
    global _engine_initialize_lock, _engine_initialize_lock_loop  # noqa: PLW0603
    loop = asyncio.get_running_loop()
    if _engine_initialize_lock is None or _engine_initialize_lock_loop is not loop:
        _engine_initialize_lock = asyncio.Lock()
        _engine_initialize_lock_loop = loop
    return _engine_initialize_lock
