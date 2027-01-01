"""KnowledgeEngine 生命周期测试（公开构造注入，不再操纵全局模式标志）。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from komari_bot.plugins.komari_knowledge.engine import (
    KnowledgeEngine,
    create_standalone_knowledge_engine,
    initialize_engine,
    state,
)
from tests.db.hybrid_retrieval_support import FakePool
from tests.komari_knowledge.knowledge_engine_support import (
    EMBEDDING_DIMENSION,
    RecordingEmbeddingService,
    build_knowledge_engine,
    configured_schema,
)

if TYPE_CHECKING:
    from pathlib import Path


class _ScriptedEngine:
    """可脚本化的引擎替身：只实现全局初始化所需的生命周期。"""

    def __init__(self, *, fail: bool = False, delay: float = 0.0) -> None:
        self.fail = fail
        self.delay = delay
        self.initialize_calls = 0
        self.closed = False

    async def initialize(self) -> None:
        self.initialize_calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("boom")

    async def close(self) -> None:
        self.closed = True


async def test_initialize_engine_does_not_keep_failed_instance() -> None:
    original_engine = state.engine
    failing = _ScriptedEngine(fail=True)
    state.engine = None
    try:
        with pytest.raises(RuntimeError, match="boom"):
            await initialize_engine(lambda: failing)  # type: ignore[arg-type]
        assert state.engine is None
        assert failing.closed is True
    finally:
        state.engine = original_engine


async def test_initialize_engine_is_single_flight() -> None:
    original_engine = state.engine
    built: list[_ScriptedEngine] = []

    def _build() -> _ScriptedEngine:
        engine = _ScriptedEngine(delay=0.01)
        built.append(engine)
        return engine

    state.engine = None
    try:
        first, second = await asyncio.gather(
            initialize_engine(_build),  # type: ignore[arg-type]
            initialize_engine(_build),  # type: ignore[arg-type]
        )
        assert first is second
        assert len(built) == 1
        assert built[0].initialize_calls == 1
    finally:
        state.engine = original_engine


async def test_engine_initialize_is_idempotent() -> None:
    pool = FakePool()
    engine = build_knowledge_engine(pool=pool)

    await asyncio.gather(engine.initialize(), engine.initialize())

    assert pool.version_polls == 1


async def test_standalone_factory_uses_dotenv_embedding_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = FakePool(vector_type=f"vector({EMBEDDING_DIMENSION})")
    monkeypatch.setenv("EMBEDDING_MODEL", "bge-m3-standalone")
    monkeypatch.setenv("EMBEDDING_API_URL", "https://embed.invalid/v1/embeddings")
    monkeypatch.setenv("EMBEDDING_DIMENSION", str(EMBEDDING_DIMENSION))
    monkeypatch.setenv("EMBEDDING_API_KEY", "")

    engine = await create_standalone_knowledge_engine(
        pool=pool,
        config=configured_schema(),
    )
    try:
        await engine.initialize()
        service = engine.embedding_service
        assert service is not None
        assert service.config.embedding_model == "bge-m3-standalone"
        assert service.config.embedding_dimension == EMBEDDING_DIMENSION
    finally:
        await engine.close()


async def test_standalone_factory_accepts_injected_embedding_service() -> None:
    pool = FakePool()
    service = RecordingEmbeddingService()
    engine = await create_standalone_knowledge_engine(
        pool=pool,
        config=configured_schema(),
        embedding_service=service,
    )

    await engine.initialize()
    await engine.close()

    assert engine.embedding_service is None
    assert service.cleaned is True


async def test_standalone_factory_fails_fast_without_embedding_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    for var in ("EMBEDDING_MODEL", "EMBEDDING_API_URL", "EMBEDDING_DIMENSION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        "nonebot.plugin.get_driver",
        lambda: (_ for _ in ()).throw(ValueError("no driver")),
    )

    with pytest.raises(ValidationError):
        await create_standalone_knowledge_engine(
            pool=FakePool(),
            config=configured_schema(),
        )


def test_knowledge_engine_requires_explicit_store() -> None:
    with pytest.raises(TypeError):
        KnowledgeEngine()  # type: ignore[call-arg]
