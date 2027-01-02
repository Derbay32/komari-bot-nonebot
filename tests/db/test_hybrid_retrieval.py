"""共享混合检索深模块的公开行为测试（单飞初始化与维度校验）。"""

from __future__ import annotations

import ast
import asyncio
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from time import monotonic

import pytest

from komari_bot.db import versioned_keyword_index as versioned_keyword_index_module
from komari_bot.db.hybrid_retrieval import (
    UNSET,
    HybridRetrievalDescriptor,
    HybridRetrievalStore,
    LoopBoundLock,
)
from komari_bot.llm.content_budget import ContentValidationError
from tests.db.hybrid_retrieval_support import (
    PROBE_DESCRIPTOR,
    PROBE_DIMENSION,
    FakePool,
    ProbeConfig,
    ProbeEntry,
    ProbeHit,
    probe_vector,
)

HYBRID_RETRIEVAL_PATH = (
    Path(__file__).resolve().parents[2] / "komari_bot" / "db" / "hybrid_retrieval.py"
)


def build_store(
    pool: FakePool | None,
    *,
    config: ProbeConfig | None = None,
    expected_dimension: int | None = PROBE_DIMENSION,
    embedding_calls: list[str] | None = None,
    descriptor: HybridRetrievalDescriptor = PROBE_DESCRIPTOR,
) -> HybridRetrievalStore:
    """用真实构造函数装配被测存储模块。"""
    recorded: list[str] = embedding_calls if embedding_calls is not None else []

    async def _embed(text: str) -> list[float]:
        recorded.append(text)
        return probe_vector(text)

    return HybridRetrievalStore(
        descriptor=descriptor,
        pool=pool,
        embed=_embed,
        config_reader=lambda: config or ProbeConfig(),
        expected_dimension_reader=lambda: expected_dimension,
    )


async def test_initialize_is_single_flight_and_builds_index_once() -> None:
    pool = FakePool(keyword_index_rows=[{"id": 1, "keywords": ["布丁"]}])
    store = build_store(pool)

    await asyncio.gather(store.initialize(), store.initialize())

    assert store.initialized is True
    assert pool.version_polls == 1
    assert pool.peak_leases == 1


async def test_initialize_rejects_embedding_dimension_mismatch() -> None:
    pool = FakePool(vector_type="vector(512)")
    store = build_store(pool)

    with pytest.raises(RuntimeError, match="KomariProbe 向量维度不匹配"):
        await store.initialize()

    assert store.initialized is False


async def test_initialize_can_be_retried_after_cleanup() -> None:
    pool = FakePool(vector_type="vector(512)")
    store = build_store(pool)

    with pytest.raises(RuntimeError, match="向量维度不匹配"):
        await store.initialize()

    pool.vector_type = f"vector({PROBE_DIMENSION})"
    await store.initialize()

    assert store.initialized is True


async def test_initialize_skips_dimension_validation_without_expected_dimension() -> (
    None
):
    pool = FakePool()
    store = build_store(pool, expected_dimension=None)

    await store.initialize()

    assert store.initialized is True
    assert not any("pg_attribute" in statement for statement, _ in pool.statements)


class _Clock:
    """可推进的单调时钟替身（只为验证版本轮询间隔）。"""

    def __init__(self) -> None:
        self.now = monotonic()

    def advance(self, seconds: float) -> None:
        self.now += seconds


def install_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(
        versioned_keyword_index_module,
        "monotonic",
        lambda: clock.now,
    )
    return clock


async def test_search_by_keyword_returns_indexed_rows() -> None:
    pool = FakePool(
        keyword_index_rows=[{"id": 1, "keywords": ["布丁"]}],
        keyword_rows=[{"id": 1, "content": "布丁很好吃"}],
    )
    store = build_store(pool)
    await store.initialize()

    hits = await store.search_by_keyword("布丁")

    assert hits == [
        ProbeHit(id=1, content="布丁很好吃", similarity=1.0, source="keyword")
    ]
    assert await store.search_by_keyword("没有这个词") == []


async def test_search_by_keyword_before_initialize_returns_empty() -> None:
    store = build_store(FakePool())

    assert await store.search_by_keyword("布丁") == []


async def test_search_by_keyword_uses_configured_order_clause() -> None:
    pool = FakePool(
        keyword_index_rows=[{"id": 1, "keywords": ["布丁"]}],
        keyword_rows=[{"id": 1, "content": "布丁很好吃"}],
    )
    descriptor = replace(PROBE_DESCRIPTOR, hit_order_clause="ORDER BY created_at DESC")
    store = build_store(pool, descriptor=descriptor)
    await store.initialize()

    await store.search_by_keyword("布丁")

    lookup = [
        statement for statement, _ in pool.statements if "id = ANY($1)" in statement
    ]
    assert lookup == [
        "SELECT id, content FROM komari_probe_entries "
        "WHERE id = ANY($1) ORDER BY created_at DESC"
    ]


async def test_search_by_keyword_sees_other_worker_version_bump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = install_clock(monkeypatch)
    pool = FakePool(
        index_version=0,
        keyword_index_rows=[{"id": 1, "keywords": ["布丁"]}],
    )
    store = build_store(pool)
    await store.initialize()
    assert await store.search_by_keyword("双皮奶") == []

    clock.advance(2.0)
    pool.index_version = 1
    pool.keyword_index_rows = [{"id": 2, "keywords": ["双皮奶"]}]
    pool.keyword_rows = [{"id": 2, "content": "双皮奶更甜"}]

    hits = await store.search_by_keyword("双皮奶")

    assert [hit.id for hit in hits] == [2]


async def test_search_by_keyword_polls_version_at_most_once_per_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_clock(monkeypatch)
    pool = FakePool(keyword_index_rows=[{"id": 1, "keywords": ["布丁"]}])
    store = build_store(pool)
    await store.initialize()

    await store.search_by_keyword("布丁")
    await store.search_by_keyword("布丁")

    assert pool.version_polls == 1


def _keyword_pool(**overrides: object) -> FakePool:
    defaults: dict[str, object] = {
        "keyword_index_rows": [{"id": 1, "keywords": ["布丁"]}],
        "keyword_rows": [{"id": 1, "content": "布丁很好吃"}],
        "vector_rows": [{"id": 2, "content": "甜点补充", "similarity": 0.9}],
    }
    defaults.update(overrides)
    return FakePool(**defaults)  # type: ignore[arg-type]


async def test_search_returns_empty_for_blank_query() -> None:
    pool = FakePool()
    store = build_store(pool)
    await store.initialize()
    recorded_before = len(pool.statements)

    assert await store.search("   ") == []
    assert len(pool.statements) == recorded_before


async def test_search_requires_initialized_store() -> None:
    store = build_store(None)

    with pytest.raises(RuntimeError, match="数据库连接池未初始化"):
        await store.search("布丁")


async def test_search_limit_zero_exits_before_index_and_embedding() -> None:
    pool = _keyword_pool()
    embedding_calls: list[str] = []
    store = build_store(pool, embedding_calls=embedding_calls)
    await store.initialize()
    recorded_before = len(pool.statements)

    assert await store.search("布丁", limit=0) == []
    assert await store.search("布丁", limit=-3) == []

    assert len(pool.statements) == recorded_before
    assert embedding_calls == []


async def test_search_merges_keyword_then_vector_and_dedups() -> None:
    pool = _keyword_pool(
        vector_rows=[
            {"id": 1, "content": "布丁很好吃", "similarity": 0.95},
            {"id": 2, "content": "甜点补充", "similarity": 0.9},
        ]
    )
    store = build_store(pool, config=ProbeConfig(similarity_threshold=0.5))
    await store.initialize()

    hits = await store.search("布丁", limit=5)

    assert [(hit.id, hit.source) for hit in hits] == [(1, "keyword"), (2, "vector")]
    assert hits[1].similarity == pytest.approx(0.9)


async def test_search_filters_vector_hits_below_threshold() -> None:
    pool = _keyword_pool(
        keyword_rows=[],
        vector_rows=[
            {"id": 2, "content": "接近", "similarity": 0.9},
            {"id": 3, "content": "很远", "similarity": 0.1},
        ],
    )
    store = build_store(pool, config=ProbeConfig(similarity_threshold=0.5))
    await store.initialize()

    hits = await store.search("布丁", limit=5)

    assert [hit.id for hit in hits] == [2]


async def test_keyword_budget_exhaustion_skips_vector_layer_and_embedding() -> None:
    pool = _keyword_pool()
    embedding_calls: list[str] = []
    store = build_store(
        pool,
        config=ProbeConfig(total_limit=5, layer1_limit=3, layer2_limit=2),
        embedding_calls=embedding_calls,
    )
    await store.initialize()

    hits = await store.search("布丁", limit=1)

    assert [hit.id for hit in hits] == [1]
    assert embedding_calls == []
    assert pool.vector_queries == []


async def test_vector_layer_limit_respects_remaining_budget() -> None:
    pool = _keyword_pool()
    store = build_store(
        pool,
        config=ProbeConfig(total_limit=10, layer1_limit=3, layer2_limit=4),
    )
    await store.initialize()

    await store.search("布丁", limit=3)

    ((_, vector_args),) = pool.vector_queries
    assert vector_args[2] == 2


async def test_search_uses_configured_total_limit_when_limit_missing() -> None:
    pool = _keyword_pool()
    store = build_store(
        pool,
        config=ProbeConfig(total_limit=1, layer1_limit=3, layer2_limit=2),
    )
    await store.initialize()

    await store.search("布丁")

    assert pool.vector_queries == []


async def test_embedding_guard_denied_keeps_keyword_hits() -> None:
    pool = _keyword_pool()
    embedding_calls: list[str] = []
    store = build_store(pool, embedding_calls=embedding_calls)
    await store.initialize()
    guard_calls: list[str] = []

    def _deny() -> bool:
        guard_calls.append("called")
        return False

    hits = await store.search("布丁", limit=5, embedding_guard=_deny)

    assert [hit.id for hit in hits] == [1]
    assert guard_calls == ["called"]
    assert embedding_calls == []
    assert pool.vector_queries == []


async def test_embedding_guard_exception_fails_closed() -> None:
    pool = _keyword_pool(keyword_rows=[])
    embedding_calls: list[str] = []
    store = build_store(pool, embedding_calls=embedding_calls)
    await store.initialize()

    def _raise() -> bool:
        raise RuntimeError("admission unavailable")  # noqa: TRY003

    hits = await store.search("布丁", limit=5, embedding_guard=_raise)

    assert hits == []
    assert embedding_calls == []
    assert pool.vector_queries == []


async def test_supplied_query_vector_skips_guard_and_embedding() -> None:
    pool = _keyword_pool(keyword_rows=[])
    embedding_calls: list[str] = []
    store = build_store(pool, embedding_calls=embedding_calls)
    await store.initialize()
    guard_calls: list[str] = []

    def _guard() -> bool:
        guard_calls.append("called")
        return False

    hits = await store.search(
        "布丁",
        limit=5,
        query_vec=[1.0, 0.0, 0.0],
        embedding_guard=_guard,
    )

    assert [hit.id for hit in hits] == [2]
    assert guard_calls == []
    assert embedding_calls == []


async def test_search_rejects_over_budget_query_before_touching_pool() -> None:
    pool = FakePool()
    store = build_store(pool)
    await store.initialize()
    recorded_before = len(pool.statements)

    with pytest.raises(ContentValidationError, match="查询文本超过字符上限"):
        await store.search("测" * 600)

    assert len(pool.statements) == recorded_before


async def test_search_rewrite_embeds_rewritten_text() -> None:
    pool = _keyword_pool(keyword_rows=[])
    embedding_calls: list[str] = []
    store = build_store(
        pool,
        config=ProbeConfig(query_rewrite_rules={"你": "小鞠"}),
        embedding_calls=embedding_calls,
    )
    await store.initialize()

    await store.search("你喜欢什么", limit=5)

    assert embedding_calls == ["小鞠喜欢什么"]


async def test_search_rewrite_discards_supplied_vector_and_rechecks_guard() -> None:
    pool = _keyword_pool(keyword_rows=[])
    embedding_calls: list[str] = []
    store = build_store(
        pool,
        config=ProbeConfig(query_rewrite_rules={"布丁": "焦糖布丁"}),
        embedding_calls=embedding_calls,
    )
    await store.initialize()
    guard_calls: list[str] = []

    def _guard() -> bool:
        guard_calls.append("called")
        return True

    await store.search(
        "布丁",
        limit=5,
        query_vec=[1.0, 0.0, 0.0],
        embedding_guard=_guard,
    )

    assert guard_calls == ["called"]
    assert embedding_calls == ["焦糖布丁"]


async def test_search_raw_query_skips_rewrite_rules() -> None:
    pool = _keyword_pool(keyword_rows=[])
    embedding_calls: list[str] = []
    store = build_store(
        pool,
        config=ProbeConfig(query_rewrite_rules={"布丁": "焦糖布丁"}),
        embedding_calls=embedding_calls,
    )
    await store.initialize()

    await store.search("布丁", limit=5, raw_query=True)

    assert embedding_calls == ["布丁"]


async def test_search_rewrite_over_budget_raises() -> None:
    pool = _keyword_pool()
    embedding_calls: list[str] = []
    store = build_store(
        pool,
        config=ProbeConfig(query_rewrite_rules={"a": "a" * 600}),
        embedding_calls=embedding_calls,
    )
    await store.initialize()

    with pytest.raises(ContentValidationError, match="改写后查询文本超过字符上限"):
        await store.search("a", limit=5)

    assert embedding_calls == []


async def test_search_normalizes_query_before_budget_validation() -> None:
    pool = _keyword_pool(keyword_rows=[])
    embedding_calls: list[str] = []
    store = build_store(pool, embedding_calls=embedding_calls)
    await store.initialize()

    await store.search("  布丁  ", limit=5)

    assert embedding_calls == ["布丁"]


def _snapshot_row(
    content: str, notes: str | None, row_version: str
) -> dict[str, object]:
    return {"content": content, "notes": notes, "row_version": row_version}


async def test_update_row_releases_connection_before_embedding() -> None:
    pool = FakePool(
        snapshot_rows=[_snapshot_row("旧内容", None, "100")], update_results=[7]
    )
    observed_leases: list[int] = []
    embedded: list[str] = []

    async def _embed(text: str) -> list[float]:
        observed_leases.append(pool.active_leases)
        embedded.append(text)
        return probe_vector(text)

    store = HybridRetrievalStore(
        descriptor=PROBE_DESCRIPTOR,
        pool=pool,
        embed=_embed,
        config_reader=lambda: ProbeConfig(),
        expected_dimension_reader=lambda: PROBE_DIMENSION,
    )
    await store.initialize()

    assert await store.update_row(7, content="新内容") is True

    assert observed_leases == [0]
    assert embedded == ["新内容"]
    ((statement, args),) = pool.update_statements
    assert "xmin::text = $2" in statement
    assert args[:2] == (7, "100")
    assert args[2] == "新内容"
    assert args[3] == str(probe_vector("新内容"))


async def test_update_row_without_reembed_field_skips_embedding() -> None:
    pool = FakePool(
        snapshot_rows=[_snapshot_row("旧内容", "旧备注", "100")], update_results=[7]
    )
    embedded: list[str] = []

    async def _embed(text: str) -> list[float]:
        embedded.append(text)
        return probe_vector(text)

    store = HybridRetrievalStore(
        descriptor=PROBE_DESCRIPTOR,
        pool=pool,
        embed=_embed,
        config_reader=lambda: ProbeConfig(),
        expected_dimension_reader=lambda: PROBE_DIMENSION,
    )
    await store.initialize()

    assert await store.update_row(7, notes=None) is True

    assert embedded == []
    ((statement, args),) = pool.update_statements
    assert "notes = $3" in statement
    assert args == (7, "100", None)


async def test_update_row_retries_on_xmin_conflict() -> None:
    pool = FakePool(
        snapshot_rows=[
            _snapshot_row("旧内容", None, "100"),
            _snapshot_row("旧内容", None, "101"),
        ],
        update_results=[None, 7],
    )
    embedded: list[str] = []
    store = build_store(pool, embedding_calls=embedded)
    await store.initialize()

    assert await store.update_row(7, content="新内容") is True

    assert len(pool.update_statements) == 2
    assert [args[1] for _, args in pool.update_statements] == ["100", "101"]
    assert embedded == ["新内容", "新内容"]


async def test_update_row_raises_after_retry_exhaustion() -> None:
    pool = FakePool(
        snapshot_rows=[
            _snapshot_row("旧内容", None, str(100 + index)) for index in range(5)
        ],
        update_results=[None, None, None, None, None],
    )
    store = build_store(pool)
    await store.initialize()

    with pytest.raises(RuntimeError, match="探针条目被并发修改次数过多"):
        await store.update_row(7, content="新内容")

    assert len(pool.update_statements) == 5


async def test_update_row_returns_false_when_row_missing() -> None:
    pool = FakePool(snapshot_rows=[None])
    embedded: list[str] = []
    store = build_store(pool, embedding_calls=embedded)
    await store.initialize()

    assert await store.update_row(7, content="新内容") is False

    assert embedded == []
    assert pool.update_statements == []


async def test_update_row_returns_false_when_row_deleted_mid_update() -> None:
    pool = FakePool(
        snapshot_rows=[_snapshot_row("旧内容", None, "100"), None],
        update_results=[None],
    )
    store = build_store(pool)
    await store.initialize()

    assert await store.update_row(7, content="新内容") is False

    assert len(pool.update_statements) == 1


async def test_update_row_rejects_all_unset_fields() -> None:
    pool = FakePool()
    store = build_store(pool)
    await store.initialize()
    recorded_before = len(pool.statements)

    with pytest.raises(ValueError, match="至少提供一个要更新的字段"):
        await store.update_row(7, content=UNSET, notes=UNSET)

    assert len(pool.statements) == recorded_before


async def test_update_row_validates_budget_before_touching_pool() -> None:
    pool = FakePool()
    store = build_store(pool)
    await store.initialize()
    recorded_before = len(pool.statements)

    with pytest.raises(ContentValidationError, match="探针内容超过字符上限"):
        await store.update_row(7, content="测" * 12_001)

    assert len(pool.statements) == recorded_before


async def test_update_row_requires_initialized_pool() -> None:
    store = build_store(None)

    with pytest.raises(RuntimeError, match="数据库连接池未初始化"):
        await store.update_row(7, content="新内容")


async def test_list_page_returns_entries_and_total() -> None:
    pool = FakePool(
        list_total=2,
        list_rows=[
            {"id": 3, "content": "布丁", "notes": None},
            {"id": 4, "content": "焦糖布丁", "notes": "甜"},
        ],
    )
    store = build_store(pool)
    await store.initialize()

    entries, total = await store.list_page(limit=2, offset=4)

    assert total == 2
    assert entries == [
        ProbeEntry(id=3, content="布丁", notes=None),
        ProbeEntry(id=4, content="焦糖布丁", notes="甜"),
    ]
    page = [
        (statement, args)
        for statement, args in pool.statements
        if "OFFSET" in statement
    ]
    ((statement, args),) = page
    assert "ORDER BY created_at DESC" in statement
    assert args == (2, 4)


async def test_list_page_passes_query_and_category_filters() -> None:
    pool = FakePool(list_total=0, list_rows=[])
    store = build_store(pool)
    await store.initialize()

    entries, total = await store.list_page(
        limit=10,
        offset=0,
        query="布丁",
        category="custom",
    )

    assert entries == []
    assert total == 0
    count = [
        (statement, args)
        for statement, args in pool.statements
        if "COUNT(*)" in statement
    ]
    ((count_statement, count_args),) = count
    assert "WHERE content ILIKE $1 AND category = $2" in count_statement
    assert count_args == ("%布丁%", "custom")
    page = [
        (statement, args)
        for statement, args in pool.statements
        if "OFFSET" in statement
    ]
    ((_, page_args),) = page
    assert page_args == ("%布丁%", "custom", 10, 0)


async def test_list_page_requires_initialized_pool() -> None:
    store = build_store(None)

    with pytest.raises(RuntimeError, match="数据库连接池未初始化"):
        await store.list_page(limit=10, offset=0)


async def test_get_by_id_uses_the_list_projection_and_returns_none() -> None:
    row = {"id": 5, "content": "布丁", "notes": None}
    pool = FakePool(
        statement_results={"WHERE id = $1": row},
        keyword_index_rows=[{"id": 5, "keywords": ["布丁"]}],
    )
    store = build_store(pool)
    await store.initialize()
    pool.statements.clear()

    entry = await store.get_by_id(5)

    assert entry == ProbeEntry(id=5, content="布丁", notes=None)
    lookup = [(statement, args) for statement, args in pool.statements]
    ((statement, args),) = lookup
    assert "SELECT id, content, notes FROM komari_probe_entries" in statement
    assert args == (5,)


async def test_get_by_id_returns_none_for_a_missing_row() -> None:
    pool = FakePool(statement_results={"WHERE id = $1": None})
    store = build_store(pool)
    await store.initialize()

    assert await store.get_by_id(404) is None


async def test_get_by_id_requires_initialized_pool() -> None:
    store = build_store(None)

    with pytest.raises(RuntimeError, match="数据库连接池未初始化"):
        await store.get_by_id(1)


async def test_delete_by_id_deletes_then_rebuilds_the_keyword_index() -> None:
    pool = FakePool(
        statement_results={"DELETE FROM komari_probe_entries": 5},
        keyword_index_rows=[{"id": 5, "keywords": ["布丁"]}],
    )
    store = build_store(pool)
    await store.initialize()
    pool.statements.clear()

    assert await store.delete_by_id(5) is True

    delete = [
        (statement, args)
        for statement, args in pool.statements
        if "DELETE FROM komari_probe_entries" in statement
    ]
    ((statement, args),) = delete
    assert "WHERE id = $1 RETURNING id" in statement
    assert args == (5,)
    # 删除与索引重建同在一条公开路径上，不得留下陈旧的关键词快照。
    assert pool.version_polls == 1


async def test_delete_by_id_returns_false_without_rebuilding_index() -> None:
    pool = FakePool(keyword_index_rows=[{"id": 5, "keywords": ["布丁"]}])
    store = build_store(pool)
    await store.initialize()
    pool.statements.clear()

    assert await store.delete_by_id(404) is False

    assert pool.version_polls == 0


async def test_delete_by_id_requires_initialized_pool() -> None:
    store = build_store(None)

    with pytest.raises(RuntimeError, match="数据库连接池未初始化"):
        await store.delete_by_id(1)


async def test_close_resets_state_and_keeps_caller_owned_pool_open() -> None:
    pool = FakePool(keyword_index_rows=[{"id": 1, "keywords": ["布丁"]}])
    store = build_store(pool)
    await store.initialize()
    await store.close()

    assert store.initialized is False
    assert pool.closed is False
    with pytest.raises(RuntimeError, match="数据库连接池未初始化"):
        await store.list_page(limit=1, offset=0)

    await store.initialize()
    assert store.initialized is True
    assert pool.closed is False


def _imported_module_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.add(node.module)
    return names


def test_hybrid_retrieval_module_has_zero_nonebot_imports() -> None:
    imported = _imported_module_names(HYBRID_RETRIEVAL_PATH)

    forbidden = {
        name for name in imported if name.startswith(("nonebot", "komari_bot.plugins"))
    }
    assert forbidden == set()
    assert "komari_bot.db.orm_connection" in imported


def test_importing_hybrid_retrieval_does_not_load_nonebot() -> None:
    code = (
        "import sys\n"
        "import komari_bot.db.hybrid_retrieval as m\n"
        "assert callable(m.HybridRetrievalStore)\n"
        "leaked = sorted(\n"
        "    name for name in sys.modules\n"
        "    if name == 'nonebot' or name.startswith('nonebot.')\n"
        "    or name.startswith('komari_bot.plugins')\n"
        ")\n"
        "print(repr(leaked))\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=HYBRID_RETRIEVAL_PATH.parents[2],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "[]"


async def test_loop_bound_lock_reuses_one_lock_per_running_loop() -> None:
    bound = LoopBoundLock()

    first = bound.get()

    assert bound.get() is first
    assert isinstance(first, asyncio.Lock)
    assert first.locked() is False


def test_loop_bound_lock_rebuilds_for_a_new_event_loop() -> None:
    bound = LoopBoundLock()

    async def _acquire() -> asyncio.Lock:
        lock = bound.get()
        await lock.acquire()
        return lock

    first = asyncio.run(_acquire())
    second = asyncio.run(_acquire())

    assert first is not second
    assert first.locked() is True
    assert second.locked() is True


async def test_embed_text_uses_injected_adapter() -> None:
    embedding_calls: list[str] = []
    store = build_store(FakePool(), embedding_calls=embedding_calls)

    vector = await store.embed_text("布丁")

    assert embedding_calls == ["布丁"]
    assert vector == probe_vector("布丁")
