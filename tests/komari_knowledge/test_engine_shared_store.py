"""知识库写入路径的无数据库（非 PG）验收测试。

覆盖 ``source_key`` 预查零嵌入短路、更新时释放连接后再向量化，以及
ADR-0006 / ADR-0020 的静态导入边界。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from komari_bot.llm.content_budget import ContentValidationError
from tests.db.hybrid_retrieval_support import FakePool
from tests.komari_knowledge.knowledge_engine_support import (
    RecordingEmbeddingService,
    build_knowledge_engine,
    configured_schema,
    deterministic_vector,
)

PLUGIN_DIR = (
    Path(__file__).resolve().parents[2] / "komari_bot" / "plugins" / "komari_knowledge"
)
ENGINE_PATH = PLUGIN_DIR / "engine.py"


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _imported_modules(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.add(node.module)
    return names


def _uses_sys_modules(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
        for node in ast.walk(tree)
    )


async def test_add_knowledge_with_existing_source_key_skips_embedding() -> None:
    pool = FakePool(statement_results={"WHERE source_key = $1": 5})
    service = RecordingEmbeddingService()
    engine = build_knowledge_engine(pool=pool, embedding_service=service)
    await engine.initialize()

    kid = await engine.add_knowledge(
        "幂等知识内容",
        ["幂等"],
        "custom",
        source_key="komari_custom:proposal:1",
    )

    assert kid == 5
    assert service.embed_calls == []
    assert not any("INSERT INTO komari_knowledge" in sql for sql, _ in pool.statements)


async def test_add_knowledge_embeds_without_holding_a_connection() -> None:
    pool = FakePool(statement_results={"INSERT INTO komari_knowledge": 9})
    observed_leases: list[int] = []

    async def _record_leases(_text: str) -> None:
        observed_leases.append(pool.active_leases)

    service = RecordingEmbeddingService(on_embed=_record_leases)
    engine = build_knowledge_engine(pool=pool, embedding_service=service)
    await engine.initialize()

    kid = await engine.add_knowledge("新知识内容", ["新知识"])

    assert kid == 9
    assert observed_leases == [0]
    assert service.embed_calls == ["新知识内容"]
    insert = [
        (sql, args)
        for sql, args in pool.statements
        if "INSERT INTO komari_knowledge" in sql
    ]
    ((_, insert_args),) = insert
    assert insert_args[0] == "新知识内容"
    assert insert_args[3] == str(deterministic_vector("新知识内容"))


async def test_add_knowledge_validates_budget_before_source_key_lookup() -> None:
    pool = FakePool(statement_results={"WHERE source_key = $1": 5})
    service = RecordingEmbeddingService()
    engine = build_knowledge_engine(pool=pool, embedding_service=service)
    await engine.initialize()
    recorded_before = len(pool.statements)

    with pytest.raises(ContentValidationError, match="知识内容超过字符上限"):
        await engine.add_knowledge("测" * 12_001, ["测试"], source_key="proposal:1")

    assert len(pool.statements) == recorded_before
    assert service.embed_calls == []


async def test_update_knowledge_embeds_after_releasing_connection() -> None:
    pool = FakePool(
        snapshot_rows=[
            {
                "content": "旧内容",
                "keywords": [],
                "category": "general",
                "notes": None,
                "row_version": "100",
            }
        ],
        update_results=[11],
    )
    observed_leases: list[int] = []

    async def _record_leases(_text: str) -> None:
        observed_leases.append(pool.active_leases)

    service = RecordingEmbeddingService(on_embed=_record_leases)
    engine = build_knowledge_engine(
        pool=pool,
        embedding_service=service,
        config=configured_schema(),
    )
    await engine.initialize()
    pool.statements.clear()
    pool.acquired = 0

    assert await engine.update_knowledge(11, content="新内容") is True

    assert observed_leases == [0]
    assert pool.peak_leases == 1
    ((statement, args),) = pool.update_statements
    assert "xmin::text = $2" in statement
    assert args[:2] == (11, "100")


async def test_update_knowledge_returns_false_when_row_is_gone() -> None:
    pool = FakePool(snapshot_rows=[None])
    service = RecordingEmbeddingService()
    engine = build_knowledge_engine(pool=pool, embedding_service=service)
    await engine.initialize()

    assert await engine.update_knowledge(11, content="新内容") is False
    assert service.embed_calls == []


def test_engine_module_imports_neither_nonebot_nor_config_storage() -> None:
    tree = _parse(ENGINE_PATH)
    imported = _imported_modules(tree)

    assert not any(name.startswith("nonebot") for name in imported)
    assert not any("config_manager" in name for name in imported)
    assert _uses_sys_modules(tree) is False


def test_plugin_has_no_runtime_mode_probing_or_deep_config_imports() -> None:
    """ADR-0006：插件不得探测 sys.modules，也不得深导入配置存储子模块。"""
    for path in sorted(PLUGIN_DIR.glob("*.py")):
        tree = _parse(path)
        assert _uses_sys_modules(tree) is False, path.name
        deep_config_imports = {
            name
            for name in _imported_modules(tree)
            if name.startswith("komari_bot.plugins.config_manager.")
        }
        assert deep_config_imports == set(), path.name
