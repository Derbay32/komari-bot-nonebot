"""HelpEngine 检索与写入契约的无数据库（非 PG）验收测试。

共享混合检索深模块自身的生命周期、``limit <= 0`` 早退、``embedding_guard``
拦截、``xmin::text`` 并发重试与通用 CRUD 语义由
``tests/db/test_hybrid_retrieval.py`` 覆盖。本文件只固定帮助插件适配层的
对外契约：

- 帮助表关键词索引（标题 + 插件名 + 关键词分词，且索引全部行）；
- ``title\\ncontent`` 向量编码文本（新增与部分更新都重新编码）；
- 帮助插件自己的 ``limit <= 0`` 早退；
- 公开 ``search_help`` 的 ``embedding_guard`` 转发（阻断向量层仍保留关键词命中）；
- 预算校验先于外部向量化；
- 自动生成帮助条目的插件级清理。
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

import komari_bot.plugins.komari_help as help_plugin
from komari_bot.llm.content_budget import ContentValidationError
from komari_bot.plugins.komari_help import engine as help_engine_module
from tests.db.hybrid_retrieval_support import FakePool
from tests.komari_help.help_engine_support import (
    RecordingEmbeddingService,
    build_help_engine,
    configured_help_schema,
    deterministic_vector,
    help_row,
)

_SNAPSHOT = {
    "title": "旧标题",
    "content": "旧内容",
    "keywords": ["旧词"],
    "category": "other",
    "plugin_name": None,
    "notes": None,
    "row_version": "100",
}


async def test_search_returns_early_for_non_positive_limit() -> None:
    service = RecordingEmbeddingService()
    pool = FakePool(
        keyword_index_rows=[
            {"id": 7, "title": "帮助命令", "plugin_name": None, "keywords": ["帮助"]}
        ],
    )
    engine = build_help_engine(pool=pool, embedding_service=service)
    await engine.initialize()
    pool.statements.clear()

    assert await engine.search("帮助", limit=0) == []
    assert await engine.search("帮助", limit=-2) == []

    # 早退必须发生在改写、索引版本轮询与向量化之前。
    assert pool.statements == []
    assert service.embed_calls == []


async def test_keyword_layer_indexes_title_and_plugin_name_without_keywords() -> None:
    pool = FakePool(
        keyword_index_rows=[
            {
                "id": 7,
                "title": "俄罗斯轮盘",
                "plugin_name": "komari_roulette",
                "keywords": [],
            }
        ],
        keyword_rows=[
            help_row(
                help_id=7,
                title="俄罗斯轮盘",
                content="@Bot /轮盘 开局",
                category="command",
                plugin_name="komari_roulette",
            )
        ],
    )
    engine = build_help_engine(
        pool=pool,
        config=configured_help_schema(layer1_limit=3, layer2_limit=0),
    )
    await engine.initialize()

    hits = await engine.search("轮盘", limit=5)

    assert [hit.id for hit in hits] == [7]
    assert hits[0].source == "keyword"
    assert hits[0].similarity == 1.0
    assert hits[0].title == "俄罗斯轮盘"
    assert hits[0].plugin_name == "komari_roulette"
    loader_statements = [
        statement
        for statement, _ in pool.statements
        if "SELECT id, title, plugin_name, keywords FROM komari_help" in statement
    ]
    assert loader_statements, pool.statements
    # 帮助表必须索引全部行：自动生成条目常常没有 keywords。
    assert all("array_length" not in statement for statement in loader_statements), (
        loader_statements
    )
    assert any(
        "ORDER BY created_at DESC" in statement for statement, _ in pool.statements
    )


async def test_search_help_wrapper_forwards_embedding_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """公开 ``search_help`` 必须把准入回调转发到向量化之前，并保留关键词命中。"""
    service = RecordingEmbeddingService()
    pool = FakePool(
        keyword_index_rows=[
            {"id": 7, "title": "帮助命令", "plugin_name": None, "keywords": ["帮助"]}
        ],
        keyword_rows=[
            help_row(help_id=7, title="帮助命令", content="输入 .docs 查询使用说明")
        ],
    )
    engine = build_help_engine(
        pool=pool,
        embedding_service=service,
        config=configured_help_schema(layer1_limit=1, layer2_limit=1, total_limit=2),
    )
    await engine.initialize()
    monkeypatch.setattr(help_engine_module.state, "engine", engine)
    monkeypatch.setattr(
        help_plugin,
        "config_manager",
        SimpleNamespace(get=lambda: configured_help_schema(help_enabled=True)),
    )
    pool.statements.clear()
    guard_calls: list[str] = []

    def _deny() -> bool:
        guard_calls.append("called")
        return False

    hits = await help_plugin.search_help("帮助", 2, embedding_guard=_deny)

    assert [hit.id for hit in hits] == [7]
    assert hits[0].source == "keyword"
    assert guard_calls == ["called"]
    assert service.embed_calls == []
    assert pool.vector_queries == []


def test_search_help_is_keyword_only_without_raw_query_option() -> None:
    """``raw_query`` 是知识库专属开关，帮助插件顶层接口不得暴露它。"""
    assert "raw_query" not in inspect.signature(help_plugin.search_help).parameters
    assert (
        "raw_query"
        not in inspect.signature(help_engine_module.HelpEngine.search).parameters
    )


async def test_add_help_embeds_title_and_content_outside_any_lease() -> None:
    pool = FakePool(statement_results={"INSERT INTO komari_help": 11})
    observed_leases: list[int] = []

    async def _record_leases(_text: str) -> None:
        observed_leases.append(pool.active_leases)

    service = RecordingEmbeddingService(on_embed=_record_leases)
    engine = build_help_engine(pool=pool, embedding_service=service)
    await engine.initialize()
    pool.statements.clear()

    help_id = await engine.add_help(
        title="帮助命令",
        content="输入 .docs 查询使用说明",
        keywords=["docs", "帮助"],
        category="command",
        plugin_name="komari_help",
    )

    assert help_id == 11
    assert observed_leases == [0]
    assert service.embed_calls == ["帮助命令\n输入 .docs 查询使用说明"]
    insert = [
        (statement, args)
        for statement, args in pool.statements
        if "INSERT INTO komari_help" in statement
    ]
    ((_, insert_args),) = insert
    assert insert_args[0] == "帮助命令"
    assert insert_args[7] == str(deterministic_vector("帮助命令\n输入 .docs 查询使用说明"))


async def test_add_help_rejects_budget_before_embedding() -> None:
    pool = FakePool()
    service = RecordingEmbeddingService()
    engine = build_help_engine(pool=pool, embedding_service=service)

    with pytest.raises(ContentValidationError, match="帮助标题超过"):
        await engine.add_help(
            title="题" * 129,
            content="内容",
            keywords=["帮助"],
        )

    assert service.embed_calls == []
    assert pool.statements == []


async def test_partial_update_reembeds_title_and_content_after_releasing_connection() -> (
    None
):
    pool = FakePool(snapshot_rows=[dict(_SNAPSHOT)], update_results=[11])
    observed_leases: list[int] = []

    async def _record_leases(_text: str) -> None:
        observed_leases.append(pool.active_leases)

    service = RecordingEmbeddingService(on_embed=_record_leases)
    engine = build_help_engine(pool=pool, embedding_service=service)
    await engine.initialize()
    pool.statements.clear()
    pool.acquired = 0
    pool.peak_leases = 0

    assert await engine.update_help(11, title="  新标题  ") is True

    # 只改标题也必须按 ``title\ncontent`` 重新编码，且编码发生在连接租约之外。
    assert observed_leases == [0]
    assert pool.peak_leases == 1
    assert service.embed_calls == ["新标题\n旧内容"]
    snapshot_statements = [
        statement
        for statement, _ in pool.statements
        if "xmin::text AS row_version" in statement
    ]
    assert snapshot_statements, pool.statements
    assert (
        "title, content, keywords, category, plugin_name, notes"
        in snapshot_statements[0]
    )
    ((statement, args),) = pool.update_statements
    assert "xmin::text = $2" in statement
    assert args[:2] == (11, "100")


async def test_delete_auto_generated_help_counts_command_tag() -> None:
    pool = FakePool(statement_results={"DELETE FROM komari_help": "DELETE 2"})
    engine = build_help_engine(pool=pool)
    await engine.initialize()
    pool.statements.clear()

    assert await engine.delete_auto_generated_help_by_plugins({"a", "b"}) == 2

    delete_statements = [
        statement
        for statement, _ in pool.statements
        if "DELETE FROM komari_help" in statement
    ]
    assert delete_statements, pool.statements
    assert "is_auto_generated = TRUE" in delete_statements[0]
