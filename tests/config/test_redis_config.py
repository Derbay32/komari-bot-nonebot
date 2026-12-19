"""Redis 共享配置读取测试（ticket 11：PG 连接配置退役后仅剩 Redis）。"""

from __future__ import annotations

from typing import Any

import nonebot
import pytest

from komari_bot.config import redis_config as redis_config_module
from komari_bot.config.redis_config import (
    get_shared_redis_config,
    load_redis_config_from_env,
)


def test_redis_config_reads_uppercase_environment(monkeypatch: Any) -> None:
    monkeypatch.setenv("REDIS_HOST", "redis.example")
    monkeypatch.setenv("REDIS_PORT", "16379")
    monkeypatch.setenv("REDIS_PASSWORD", "redis-secret")

    config = load_redis_config_from_env()

    assert config.redis_host == "redis.example"
    assert config.redis_port == 16379
    assert config.redis_password == "redis-secret"


def test_runtime_plugin_config_error_does_not_fall_back_to_environment(
    monkeypatch: Any,
) -> None:
    get_shared_redis_config.cache_clear()
    monkeypatch.setenv("REDIS_HOST", "wrong-fallback-redis")
    monkeypatch.setattr(nonebot, "get_driver", lambda: object())

    def _raise_config_error(_schema: object) -> object:
        raise RuntimeError("运行时配置损坏")

    monkeypatch.setattr(nonebot, "get_plugin_config", _raise_config_error)

    with pytest.raises(RuntimeError, match="运行时配置损坏"):
        get_shared_redis_config()
    get_shared_redis_config.cache_clear()


def test_uninitialized_nonebot_explicitly_uses_environment(monkeypatch: Any) -> None:
    get_shared_redis_config.cache_clear()
    monkeypatch.setenv("REDIS_PORT", "17000")

    def _raise_uninitialized() -> object:
        message = "NoneBot has not been initialized."
        raise ValueError(message)

    monkeypatch.setattr(nonebot, "get_driver", _raise_uninitialized)

    config = redis_config_module.get_shared_redis_config()

    assert config.redis_port == 17000
    get_shared_redis_config.cache_clear()
