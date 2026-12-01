"""KnowledgeEngine lifecycle tests."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError

from komari_bot.plugins.komari_knowledge import engine as engine_module
from komari_bot.plugins.komari_knowledge.engine import KnowledgeEngine, state


def test_initialize_engine_does_not_keep_failed_instance(monkeypatch: Any) -> None:
    original_engine = state.engine

    async def _raise_initialize(self: KnowledgeEngine) -> None:
        del self
        raise RuntimeError("boom")

    monkeypatch.setattr(engine_module.KnowledgeEngine, "initialize", _raise_initialize)
    state.engine = None

    try:
        try:
            asyncio.run(engine_module.initialize_engine())
        except RuntimeError as exc:
            assert str(exc) == "boom"
        else:
            raise AssertionError
        assert state.engine is None
    finally:
        state.engine = original_engine


def test_initialize_engine_is_single_flight(monkeypatch: Any) -> None:
    original_engine = state.engine
    initialize_calls = 0

    async def _record_initialize(self: KnowledgeEngine) -> None:
        nonlocal initialize_calls
        del self
        initialize_calls += 1
        await asyncio.sleep(0)

    async def _run_concurrently() -> tuple[KnowledgeEngine, KnowledgeEngine]:
        first, second = await asyncio.gather(
            engine_module.initialize_engine(),
            engine_module.initialize_engine(),
        )
        return first, second

    monkeypatch.setattr(engine_module.KnowledgeEngine, "initialize", _record_initialize)
    state.engine = None
    try:
        first, second = asyncio.run(_run_concurrently())
        assert first is second
        assert initialize_calls == 1
    finally:
        state.engine = original_engine


def test_engine_instance_initialize_is_single_flight(monkeypatch: Any) -> None:
    engine = KnowledgeEngine()
    initialize_calls = 0

    async def _initialize_once() -> None:
        nonlocal initialize_calls
        initialize_calls += 1
        await asyncio.sleep(0)
        engine._initialized = True

    async def _run_concurrently() -> None:
        await asyncio.gather(engine.initialize(), engine.initialize())

    monkeypatch.setattr(engine, "_initialize_once", _initialize_once)

    asyncio.run(_run_concurrently())

    assert initialize_calls == 1


@pytest.mark.asyncio
async def test_standalone_initialize_uses_dotenv_embedding_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_nonebot_mode = state.nonebot_mode
    original_standalone = state.standalone_config
    state.nonebot_mode = False
    state.standalone_config = engine_module.DynamicConfigSchema()

    class _FakePool:
        async def close(self) -> None:
            return None

    async def _noop_async(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setenv("EMBEDDING_MODEL", "bge-m3-standalone")
    monkeypatch.setenv("EMBEDDING_API_URL", "https://embed.invalid/v1/embeddings")
    monkeypatch.setenv("EMBEDDING_DIMENSION", "1024")
    monkeypatch.setenv("EMBEDDING_API_KEY", "")
    monkeypatch.setattr(
        engine_module, "get_shared_orm_connection_pool", lambda: _FakePool()
    )
    monkeypatch.setattr(
        engine_module, "ensure_vector_column_dimension", _noop_async
    )
    monkeypatch.setattr(KnowledgeEngine, "_build_keyword_index", _noop_async)

    engine = KnowledgeEngine()
    try:
        await engine.initialize()
        assert engine._embedding_service is not None
        assert engine._embedding_service.config.embedding_model == "bge-m3-standalone"
        assert engine._embedding_service.config.embedding_dimension == 1024
        assert engine._resolve_expected_embedding_dimension() == 1024
    finally:
        await engine.close()
        state.nonebot_mode = original_nonebot_mode
        state.standalone_config = original_standalone


@pytest.mark.asyncio
async def test_standalone_initialize_fails_fast_without_embedding_env(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_nonebot_mode = state.nonebot_mode
    original_standalone = state.standalone_config
    state.nonebot_mode = False
    state.standalone_config = engine_module.DynamicConfigSchema()
    monkeypatch.chdir(tmp_path)
    for var in ("EMBEDDING_MODEL", "EMBEDDING_API_URL", "EMBEDDING_DIMENSION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        "nonebot.plugin.get_driver",
        lambda: (_ for _ in ()).throw(ValueError("no driver")),
    )

    engine = KnowledgeEngine()
    try:
        with pytest.raises(ValidationError):
            await engine.initialize()
    finally:
        await engine.close()
        state.nonebot_mode = original_nonebot_mode
        state.standalone_config = original_standalone
