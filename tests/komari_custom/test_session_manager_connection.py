"""komari_custom Redis 客户端连接边界测试（实例级所有权与单飞初始化）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from komari_bot.plugins.komari_custom import session_manager as session_manager_module
from komari_bot.plugins.komari_custom.session_manager import CustomSessionManager


class _ConfigManager:
    async def get_async(self) -> object:
        await asyncio.sleep(0)
        return SimpleNamespace(redis_db=7)


class _Connection:
    """记录自身是否被关闭的假连接。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


def _install_fake_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[dict[str, object]], list[_Connection]]:
    created: list[dict[str, object]] = []
    connections: list[_Connection] = []

    def _connection_factory(**kwargs: object) -> _Connection:
        created.append(kwargs)
        connection = _Connection(f"connection-{len(connections) + 1}")
        connections.append(connection)
        return connection

    monkeypatch.setattr(
        session_manager_module,
        "get_shared_redis_config",
        lambda: SimpleNamespace(
            redis_host="redis.internal",
            redis_port=6380,
            redis_password="p@ss:/?#word",
        ),
    )
    monkeypatch.setattr(
        session_manager_module.aioredis,
        "Redis",
        _connection_factory,
    )
    return created, connections


def test_lazy_client_is_per_instance_single_flight_and_owned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created, connections = _install_fake_redis(monkeypatch)
    first_manager = CustomSessionManager(_ConfigManager())
    second_manager = CustomSessionManager(_ConfigManager())

    async def _initialize() -> tuple[Any, Any, Any]:
        first_client, first_again = await asyncio.gather(
            first_manager._get_client(),
            first_manager._get_client(),
        )
        second_client = await second_manager._get_client()
        return first_client, first_again, second_client

    first_client, first_again, second_client = asyncio.run(_initialize())

    assert first_client is first_again
    assert first_client is not second_client
    assert first_client is connections[0]
    assert second_client is connections[1]
    assert created == [
        {
            "host": "redis.internal",
            "port": 6380,
            "db": 7,
            "password": "p@ss:/?#word",
            "decode_responses": True,
            "encoding": "utf-8",
        },
        {
            "host": "redis.internal",
            "port": 6380,
            "db": 7,
            "password": "p@ss:/?#word",
            "decode_responses": True,
            "encoding": "utf-8",
        },
    ]

    asyncio.run(first_manager.close())

    assert connections[0].closed is True
    assert connections[1].closed is False
    assert first_manager._redis_client is None
    assert second_manager._redis_client is second_client


def test_injected_client_is_preserved_and_never_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del monkeypatch
    injected = _Connection("injected")
    manager = CustomSessionManager(_ConfigManager(), redis_client=injected)

    asyncio.run(manager.close())

    assert injected.closed is False
    assert manager._redis_client is injected
    assert manager._owns_client is False


def test_missing_client_and_config_manager_fails_loudly() -> None:
    manager = CustomSessionManager()

    async def _run() -> None:
        with pytest.raises(RuntimeError, match="Redis 客户端与配置管理器"):
            await manager._get_client()

    asyncio.run(_run())


def test_owned_manager_never_reconnects_after_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关闭后进入终态：懒加载不得重建连接（避免泄漏孤儿 Redis 客户端）。"""
    created, connections = _install_fake_redis(monkeypatch)
    manager = CustomSessionManager(_ConfigManager())

    async def _run() -> None:
        first = await manager._get_client()
        assert first is connections[0]
        await manager.close()
        assert connections[0].closed is True
        assert manager._closed is True
        with pytest.raises(RuntimeError, match="编辑会话管理器已关闭"):
            await manager._get_client()
        with pytest.raises(RuntimeError, match="编辑会话管理器已关闭"):
            await manager.get_session(100, "200")

    asyncio.run(_run())

    assert len(created) == 1
    assert len(connections) == 1
