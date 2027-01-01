"""知识库与帮助插件生命周期 / 启动守卫的统一（参数化）验收测试。

按 replace-don't-layer 原则，两个插件高度镜像的生命周期与启动守卫测试只保留
这一份：全部通过真实公开接缝（``initialize_engine`` / ``create_standalone_*`` /
模块级 ``on_startup`` / ``on_shutdown``）验证，不重载模块、不操纵
``sys.modules``、不断言私有 ``_build_runtime_engine``。

共享混合检索存储自身的单飞初始化、维度校验、``LoopBoundLock`` 与读写语义由
``tests/db/test_hybrid_retrieval.py`` 覆盖；本文件只固定"插件装配层"的对外
契约。
"""

from __future__ import annotations

import asyncio
import importlib
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from komari_bot.db.hybrid_retrieval import LoopBoundLock
from tests.db.hybrid_retrieval_support import EMBEDDING_DIMENSION, FakePool

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

PLUGIN_NAMES = ("komari_knowledge", "komari_help")


class PluginCase:
    """一个插件的装配接缝：模块、显式工厂与测试用构造替身。"""

    def __init__(self, plugin_name: str) -> None:
        self.plugin_name = plugin_name
        self.package: ModuleType = importlib.import_module(
            f"komari_bot.plugins.{plugin_name}"
        )
        self.engine_module: ModuleType = importlib.import_module(
            f"komari_bot.plugins.{plugin_name}.engine"
        )
        self.build_engine: Callable[..., Any]
        self.config_factory: Callable[..., Any]
        if plugin_name == "komari_knowledge":
            from tests.komari_knowledge.knowledge_engine_support import (
                build_knowledge_engine,
                configured_schema,
            )

            self.build_engine = build_knowledge_engine
            self.config_factory = configured_schema
            self.engine_class = self.engine_module.KnowledgeEngine
            self.standalone_factory = (
                self.engine_module.create_standalone_knowledge_engine
            )
            self.enabled_flag = "knowledge_enabled"
        else:
            from tests.komari_help.help_engine_support import (
                build_help_engine,
                configured_help_schema,
            )

            self.build_engine = build_help_engine
            self.config_factory = configured_help_schema
            self.engine_class = self.engine_module.HelpEngine
            self.standalone_factory = self.engine_module.create_standalone_help_engine
            self.enabled_flag = "help_enabled"

    def config(self, **overrides: Any) -> Any:
        """构造本插件的强类型配置对象（默认启用）。"""
        values: dict[str, Any] = {self.enabled_flag: True}
        if self.plugin_name == "komari_help":
            values["auto_scan_on_startup"] = False
        values.update(overrides)
        return self.config_factory(**values)


@pytest.fixture(params=PLUGIN_NAMES)
def plugin(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> PluginCase:
    """参数化的插件装配接缝（两个插件使用同一套断言），并复位全局引擎。"""
    case = PluginCase(request.param)
    for name in PLUGIN_NAMES:
        module = importlib.import_module(f"komari_bot.plugins.{name}.engine")
        monkeypatch.setattr(module.state, "engine", None)
    return case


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


class _StubConfigManager:
    """配置管理器替身：只提供插件入口用到的 ``get`` / ``get_async``。"""

    def __init__(self, config: object) -> None:
        self._config = config

    def get(self) -> object:
        return self._config

    async def get_async(self) -> object:
        return self._config


def _patch_config_manager(
    plugin: PluginCase,
    monkeypatch: pytest.MonkeyPatch,
    **overrides: Any,
) -> object:
    """把插件入口的配置管理器换成测试对象，返回其中的配置快照。"""
    config = plugin.config(**overrides)
    monkeypatch.setattr(plugin.package, "config_manager", _StubConfigManager(config))
    return config


# ---------- 全局单飞初始化 ----------


async def test_initialize_engine_does_not_keep_failed_instance(
    plugin: PluginCase,
) -> None:
    failing = _ScriptedEngine(fail=True)

    with pytest.raises(RuntimeError, match="boom"):
        await plugin.engine_module.initialize_engine(lambda: failing)  # type: ignore[arg-type]

    assert plugin.engine_module.state.engine is None
    assert failing.closed is True


async def test_initialize_engine_is_single_flight(plugin: PluginCase) -> None:
    built: list[_ScriptedEngine] = []

    def _build() -> _ScriptedEngine:
        engine = _ScriptedEngine(delay=0.01)
        built.append(engine)
        return engine

    first, second = await asyncio.gather(
        plugin.engine_module.initialize_engine(_build),  # type: ignore[arg-type]
        plugin.engine_module.initialize_engine(_build),  # type: ignore[arg-type]
    )

    assert first is second
    assert len(built) == 1
    assert built[0].initialize_calls == 1


async def test_engine_initialize_is_idempotent(plugin: PluginCase) -> None:
    pool = FakePool()
    engine = plugin.build_engine(pool=pool)

    await asyncio.gather(engine.initialize(), engine.initialize())

    assert pool.version_polls == 1


def test_engine_requires_explicit_store(plugin: PluginCase) -> None:
    with pytest.raises(TypeError):
        plugin.engine_class()  # type: ignore[call-arg]


def test_plugin_state_owns_the_initialization_lock(plugin: PluginCase) -> None:
    """模块全局锁由 ``PluginState`` 持有，不再是散落的模块级可变全局。"""
    state = plugin.engine_module.state

    assert isinstance(state.initialize_lock, LoopBoundLock)
    assert not hasattr(plugin.engine_module, "_engine_initialize_lock")


# ---------- ADR-0020 显式独立工厂 ----------


async def test_standalone_factory_uses_dotenv_embedding_config(
    plugin: PluginCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = FakePool(vector_type=f"vector({EMBEDDING_DIMENSION})")
    model = f"bge-m3-{plugin.plugin_name}-standalone"
    monkeypatch.setenv("EMBEDDING_MODEL", model)
    monkeypatch.setenv("EMBEDDING_API_URL", "https://embed.invalid/v1/embeddings")
    monkeypatch.setenv("EMBEDDING_DIMENSION", str(EMBEDDING_DIMENSION))
    monkeypatch.setenv("EMBEDDING_API_KEY", "")

    engine = await plugin.standalone_factory(pool=pool, config=plugin.config())
    try:
        await engine.initialize()
        service = engine.embedding_service
        assert service is not None
        assert service.config.embedding_model == model
        assert service.config.embedding_dimension == EMBEDDING_DIMENSION
    finally:
        await engine.close()


async def test_standalone_factory_accepts_injected_embedding_service(
    plugin: PluginCase,
) -> None:
    from tests.db.hybrid_retrieval_support import RecordingEmbeddingService

    service = RecordingEmbeddingService()
    engine = await plugin.standalone_factory(
        pool=FakePool(),
        config=plugin.config(),
        embedding_service=service,
    )

    await engine.initialize()
    await engine.close()

    assert engine.embedding_service is None
    assert service.cleaned is True


async def test_standalone_factory_fails_fast_without_embedding_env(
    plugin: PluginCase,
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
        await plugin.standalone_factory(pool=FakePool(), config=plugin.config())


# ---------- 启动守卫 ----------


async def test_on_startup_skips_when_plugin_switch_is_off(
    plugin: PluginCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_config_manager(plugin, monkeypatch, **{plugin.enabled_flag: False})
    calls: list[object] = []

    async def _initialize(build_engine: object) -> object:
        calls.append(build_engine)
        return SimpleNamespace()

    monkeypatch.setattr(plugin.package, "initialize_engine", _initialize)
    monkeypatch.setattr(plugin.package, "is_orm_database_url_configured", lambda: True)

    await plugin.package.on_startup()

    assert calls == []


async def test_on_startup_skips_when_database_url_is_unconfigured(
    plugin: PluginCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_config_manager(plugin, monkeypatch)
    calls: list[object] = []

    async def _initialize(build_engine: object) -> object:
        calls.append(build_engine)
        return SimpleNamespace()

    monkeypatch.setattr(plugin.package, "initialize_engine", _initialize)
    monkeypatch.setattr(plugin.package, "is_orm_database_url_configured", lambda: False)

    await plugin.package.on_startup()

    assert calls == []


async def test_on_startup_initializes_engine_when_admitted(
    plugin: PluginCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_config_manager(plugin, monkeypatch)
    calls: list[object] = []

    async def _initialize(build_engine: object) -> object:
        calls.append(build_engine)
        return SimpleNamespace()

    monkeypatch.setattr(plugin.package, "initialize_engine", _initialize)
    monkeypatch.setattr(plugin.package, "is_orm_database_url_configured", lambda: True)

    await plugin.package.on_startup()

    assert len(calls) == 1


async def test_on_startup_fails_loudly_without_runtime_configuration(
    plugin: PluginCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """干净 Python 进程导入后直接调用启动钩子必须明确失败，不得静默成功。"""
    monkeypatch.setattr(plugin.package, "config_manager", None)

    with pytest.raises(RuntimeError, match="NoneBot 运行时"):
        await plugin.package.on_startup()


async def test_on_shutdown_closes_the_global_engine(
    plugin: PluginCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _ScriptedEngine()
    monkeypatch.setattr(plugin.package, "get_engine", lambda: engine)

    await plugin.package.on_shutdown()

    assert engine.closed is True
