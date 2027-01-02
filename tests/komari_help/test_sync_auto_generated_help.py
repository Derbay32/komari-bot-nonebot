"""Komari Help 自动同步逻辑测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from komari_bot.plugins.komari_help import engine as help_engine_module
from komari_bot.plugins.komari_help.scanner import (
    HelpScanAlreadyRunningError,
    scan_and_sync,
)
from tests.db.hybrid_retrieval_support import FakePool
from tests.komari_help.help_engine_support import (
    RecordingEmbeddingService,
    build_help_engine,
    configured_help_schema,
)

if TYPE_CHECKING:
    from komari_bot.plugins.komari_help.engine import HelpEngine


@pytest.fixture(autouse=True)
def _inject_config_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """进程级配置读取器由插件入口显式装配；测试同模式显式注入。"""
    config = configured_help_schema()
    monkeypatch.setattr(help_engine_module.state, "config_reader", lambda: config)


class _FakeScanLeaseEngine:
    index_rebuild_count: int
    scan_lease_owner: str | None = None

    async def acquire_scan_lease(
        self,
        owner_token: str,
        *,
        lease_seconds: int,
    ) -> bool:
        assert owner_token
        assert lease_seconds > 0
        self.scan_lease_owner = owner_token
        return True

    async def renew_scan_lease(
        self,
        owner_token: str,
        *,
        lease_seconds: int,
    ) -> bool:
        assert owner_token == self.scan_lease_owner
        assert lease_seconds > 0
        return True

    async def release_scan_lease(self, owner_token: str) -> None:
        assert owner_token == self.scan_lease_owner
        self.scan_lease_owner = None

    async def rebuild_keyword_index(self) -> None:
        self.index_rebuild_count += 1


def test_scan_and_sync_rebuilds_keyword_index_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins = [
        SimpleNamespace(
            name="demo_plugin",
            metadata=SimpleNamespace(
                name="演示插件",
                description="提供演示命令",
                usage="/demo help",
            ),
        ),
        SimpleNamespace(
            name="quiet_plugin",
            metadata=SimpleNamespace(
                name="静默插件",
                description="不会发生变化",
                usage="/quiet help",
            ),
        ),
    ]

    class _FakeEngine(_FakeScanLeaseEngine):
        def __init__(self) -> None:
            self.sync_calls: list[dict[str, object]] = []
            self.index_rebuild_count = 0
            self.delete_calls: list[tuple[set[str], bool]] = []

        async def delete_auto_generated_help_by_plugins(
            self,
            plugin_names: set[str],
            *,
            rebuild_index: bool = True,
        ) -> int:
            self.delete_calls.append((plugin_names, rebuild_index))
            return 0

        async def sync_auto_generated_help(self, **kwargs: object) -> bool:
            self.sync_calls.append(kwargs)
            return kwargs["plugin_name"] == "demo_plugin"

    monkeypatch.setattr(
        "komari_bot.plugins.komari_help.scanner.get_loaded_plugins",
        lambda: plugins,
    )
    engine = _FakeEngine()

    updated_count = asyncio.run(scan_and_sync(cast("HelpEngine", engine)))

    assert updated_count == 1
    assert engine.delete_calls == [(set(), False)]
    assert [call["rebuild_index"] for call in engine.sync_calls] == [False, False]
    assert engine.index_rebuild_count == 1


def test_scan_and_sync_skips_disabled_plugins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins = [
        SimpleNamespace(
            name="demo_plugin",
            metadata=SimpleNamespace(
                name="演示插件",
                description="提供演示命令",
                usage="/demo help",
            ),
        ),
        SimpleNamespace(
            name="enabled_plugin",
            metadata=SimpleNamespace(
                name="可用插件",
                description="仍会被同步",
                usage="/enabled help",
            ),
        ),
    ]

    class _FakeEngine(_FakeScanLeaseEngine):
        def __init__(self) -> None:
            self.sync_calls: list[dict[str, object]] = []
            self.index_rebuild_count = 0
            self.delete_calls: list[tuple[set[str], bool]] = []

        async def delete_auto_generated_help_by_plugins(
            self,
            plugin_names: set[str],
            *,
            rebuild_index: bool = True,
        ) -> int:
            self.delete_calls.append((plugin_names, rebuild_index))
            return 1 if "demo_plugin" in plugin_names else 0

        async def sync_auto_generated_help(self, **kwargs: object) -> bool:
            self.sync_calls.append(kwargs)
            return True

    monkeypatch.setattr(
        "komari_bot.plugins.komari_help.scanner.get_loaded_plugins",
        lambda: plugins,
    )
    monkeypatch.setattr(
        "komari_bot.plugins.komari_help.scanner.get_disabled_auto_help_plugins",
        lambda: {"demo_plugin"},
    )
    engine = _FakeEngine()

    updated_count = asyncio.run(scan_and_sync(cast("HelpEngine", engine)))

    assert updated_count == 1
    assert engine.delete_calls == [({"demo_plugin"}, False)]
    assert [call["plugin_name"] for call in engine.sync_calls] == ["enabled_plugin"]
    assert engine.index_rebuild_count == 1


async def test_sync_auto_generated_help_returns_false_for_disabled_plugin() -> None:
    pool = FakePool()
    service = RecordingEmbeddingService()
    engine = build_help_engine(
        pool=pool,
        embedding_service=service,
        config=configured_help_schema(disabled_auto_help_plugins=["demo_plugin"]),
    )
    await engine.initialize()
    pool.statements.clear()

    changed = await engine.sync_auto_generated_help(
        plugin_name="demo_plugin",
        title="演示插件",
        content="/demo help",
        keywords=["演示", "帮助"],
    )

    assert changed is False
    assert service.embed_calls == []
    assert pool.statements == []


def test_scan_and_sync_rebuilds_index_when_only_disabled_cleanup_happens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeEngine(_FakeScanLeaseEngine):
        def __init__(self) -> None:
            self.index_rebuild_count = 0
            self.delete_calls: list[tuple[set[str], bool]] = []

        async def delete_auto_generated_help_by_plugins(
            self,
            plugin_names: set[str],
            *,
            rebuild_index: bool = True,
        ) -> int:
            self.delete_calls.append((plugin_names, rebuild_index))
            return 2

        async def sync_auto_generated_help(self, **_kwargs: object) -> bool:
            raise AssertionError

    monkeypatch.setattr(
        "komari_bot.plugins.komari_help.scanner.get_loaded_plugins",
        list,
    )
    monkeypatch.setattr(
        "komari_bot.plugins.komari_help.scanner.get_disabled_auto_help_plugins",
        lambda: {"demo_plugin"},
    )
    engine = _FakeEngine()

    updated_count = asyncio.run(scan_and_sync(cast("HelpEngine", engine)))

    assert updated_count == 0
    assert engine.delete_calls == [({"demo_plugin"}, False)]
    assert engine.index_rebuild_count == 1


def test_scan_and_sync_rejects_second_worker_without_touching_data() -> None:
    class _BusyEngine(_FakeScanLeaseEngine):
        index_rebuild_count = 0
        data_accessed = False

        async def acquire_scan_lease(
            self,
            owner_token: str,
            *,
            lease_seconds: int,
        ) -> bool:
            assert owner_token
            assert lease_seconds > 0
            return False

        async def delete_auto_generated_help_by_plugins(
            self,
            _plugin_names: set[str],
            *,
            rebuild_index: bool = True,
        ) -> int:
            del rebuild_index
            self.data_accessed = True
            return 0

    engine = _BusyEngine()

    with pytest.raises(HelpScanAlreadyRunningError):
        asyncio.run(scan_and_sync(cast("HelpEngine", engine)))

    assert engine.data_accessed is False
