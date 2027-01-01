"""komari_help 模块级配置读取器接缝（ADR-0020 显式装配，不做框架探测）。

帮助插件的渲染、扫描排除名单与检索共用同一份进程级配置读取器；知识库
没有这一层接缝（它的配置只经共享检索存储与插件入口读取）。因此这一组
断言只属于帮助插件，不参与两插件镜像用例的合并。
"""

from __future__ import annotations

import pytest

from komari_bot.plugins.komari_help import engine as engine_module
from komari_bot.plugins.komari_help.engine import (
    configure_config_reader,
    get_config,
    get_disabled_auto_help_plugins,
    state,
)
from tests.komari_help.help_engine_support import configured_help_schema


def test_module_config_seam_is_explicitly_injected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """进程级配置读取器由插件入口显式装配，不再探测 ``sys.modules``。"""
    config = configured_help_schema(
        disabled_auto_help_plugins=["demo_plugin", "  "],
    )
    monkeypatch.setattr(state, "config_reader", lambda: config)

    assert get_config() is config
    assert get_disabled_auto_help_plugins() == {"demo_plugin"}


def test_module_config_seam_fails_loudly_without_injection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(state, "config_reader", None)

    with pytest.raises(RuntimeError, match="配置读取器"):
        engine_module.get_config()


def test_configure_config_reader_installs_the_reader() -> None:
    """插件入口注入的读取器就是读取路径本身，没有第二份回退来源。"""
    config = configured_help_schema()
    previous = state.config_reader

    try:
        configure_config_reader(lambda: config)

        assert get_config() is config
    finally:
        state.config_reader = previous
