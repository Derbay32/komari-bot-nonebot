"""TSK-203 自动聊天原文查询可跳过旧查询改写规则。

``raw_query`` 只属于知识库领域：本文件固定它在引擎与顶层包装面上的
关键字专用形态，并验证默认 False 的既有改写语义。
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import komari_bot.plugins.komari_knowledge as knowledge_plugin
from komari_bot.plugins.komari_knowledge import engine as engine_module
from tests.db.hybrid_retrieval_support import FakePool
from tests.komari_knowledge.knowledge_engine_support import (
    RecordingEmbeddingService,
    build_knowledge_engine,
    configured_schema,
)

if TYPE_CHECKING:
    import pytest


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        total_limit=5,
        layer1_limit=3,
        layer2_limit=3,
        query_rewrite_rules={"你": "小鞠"},
        knowledge_enabled=True,
    )


async def test_engine_applies_rewrite_by_default_and_raw_query_bypasses_it() -> None:
    service = RecordingEmbeddingService()
    engine = build_knowledge_engine(
        pool=FakePool(),
        embedding_service=service,
        config=configured_schema(
            query_rewrite_rules={"你": "小鞠"},
            layer1_limit=0,
            layer2_limit=2,
        ),
    )
    await engine.initialize()

    await engine.search("你喜欢什么")
    assert service.embed_calls == ["小鞠喜欢什么"]

    service.embed_calls.clear()
    await engine.search("你喜欢什么", raw_query=True)
    assert service.embed_calls == ["你喜欢什么"]


def test_public_search_wrapper_passes_raw_query_only_when_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    class _WrapperEngine:
        async def search(
            self,
            query: str,
            limit: int | None = None,
            **kwargs: object,
        ) -> list[Any]:
            calls.append({"query": query, "limit": limit, **kwargs})
            return []

    monkeypatch.setattr(knowledge_plugin, "get_engine", lambda: _WrapperEngine())
    monkeypatch.setattr(
        knowledge_plugin,
        "config_manager",
        SimpleNamespace(get=_config),
    )

    guard = lambda: True  # noqa: E731
    asyncio.run(knowledge_plugin.search_knowledge("原文", 3, embedding_guard=guard))
    assert calls[-1] == {
        "query": "原文",
        "limit": 3,
        "query_vec": None,
        "embedding_guard": guard,
        "raw_query": False,
    }

    asyncio.run(
        knowledge_plugin.search_knowledge(
            "原文",
            3,
            embedding_guard=guard,
            raw_query=True,
        )
    )
    assert calls[-1]["raw_query"] is True


def test_raw_query_is_keyword_only_public_option() -> None:
    signature = inspect.signature(knowledge_plugin.search_knowledge)
    parameter = signature.parameters["raw_query"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is False

    engine_signature = inspect.signature(engine_module.KnowledgeEngine.search)
    engine_parameter = engine_signature.parameters["raw_query"]
    assert engine_parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert engine_parameter.default is False
