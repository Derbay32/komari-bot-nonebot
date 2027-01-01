"""TSK-203 自动聊天原文查询可跳过旧查询改写规则。"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import sys
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from tests.db.hybrid_retrieval_support import FakePool
from tests.komari_knowledge.knowledge_engine_support import (
    RecordingEmbeddingService,
    build_knowledge_engine,
    configured_schema,
)

if TYPE_CHECKING:
    import pytest

engine_module = import_module("komari_bot.plugins.komari_knowledge.engine")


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


def _load_public_wrapper(monkeypatch: pytest.MonkeyPatch) -> Any:
    import nonebot

    class _DriverStub:
        def on_startup(self, callback: Any) -> Any:
            return callback

        def on_shutdown(self, callback: Any) -> Any:
            return callback

    monkeypatch.setattr(nonebot, "get_driver", lambda: _DriverStub())
    package_dir = (
        Path(__file__).resolve().parents[2]
        / "komari_bot"
        / "plugins"
        / "komari_knowledge"
    )
    package_name = "komari_bot.plugins.komari_knowledge"
    previous_package = sys.modules.get(package_name)
    spec = importlib.util.spec_from_file_location(
        package_name,
        package_dir / "__init__.py",
        submodule_search_locations=[str(package_dir)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if previous_package is None:
            sys.modules.pop(package_name, None)
        else:
            sys.modules[package_name] = previous_package
    return module


def test_public_search_wrapper_passes_raw_query_only_when_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []
    wrapper = _load_public_wrapper(monkeypatch)

    class _WrapperEngine:
        async def search(
            self,
            query: str,
            limit: int | None = None,
            **kwargs: object,
        ) -> list[Any]:
            calls.append({"query": query, "limit": limit, **kwargs})
            return []

    monkeypatch.setattr(wrapper, "get_engine", lambda: _WrapperEngine())
    monkeypatch.setattr(
        wrapper,
        "config_manager",
        SimpleNamespace(get=lambda: _config()),
    )

    guard = lambda: True  # noqa: E731
    asyncio.run(wrapper.search_knowledge("原文", 3, embedding_guard=guard))
    assert calls[-1] == {
        "query": "原文",
        "limit": 3,
        "query_vec": None,
        "embedding_guard": guard,
        "raw_query": False,
    }

    asyncio.run(
        wrapper.search_knowledge(
            "原文",
            3,
            embedding_guard=guard,
            raw_query=True,
        )
    )
    assert calls[-1]["raw_query"] is True


def test_raw_query_is_keyword_only_public_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrapper = _load_public_wrapper(monkeypatch)
    signature = inspect.signature(wrapper.search_knowledge)
    parameter = signature.parameters["raw_query"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is False

    engine_signature = inspect.signature(engine_module.KnowledgeEngine.search)
    engine_parameter = engine_signature.parameters["raw_query"]
    assert engine_parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert engine_parameter.default is False
