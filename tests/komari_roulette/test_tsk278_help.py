# ruff: noqa: RUF001
"""TSK-278 RED baseline: help is provided by komari_help metadata.usage.

TSK-266 10.1: roulette help lives in the existing ``komari_help`` scanner via
``PluginMetadata.usage``; there is no ``/轮盘 帮助`` command.
"""

from __future__ import annotations

# 已确认的四份帮助文案的关键片段（TSK-266 10.1 / 6a9bf92b）。
ROULETTE_USAGE_MARKERS = (
    "俄罗斯轮盘",
    "2～6 人参与",
    "@Bot /轮盘 开局",
    "俄罗斯轮盘 · 等候帮助",
    "俄罗斯轮盘 · 行动帮助",
    "俄罗斯轮盘 · 奖励选择帮助",
    "道具字母固定为",
    "A＝放大镜",
    "奖励 替换",
    "D<玩家编号>",
    "转让 <玩家编号>",
)


def test_roulette_plugin_declares_help_in_metadata_usage() -> None:
    # RED: 生产插件必须暴露 __plugin_meta__（usage 收录四份已确认文案）。
    from komari_bot.plugins.komari_roulette import __plugin_meta__

    assert __plugin_meta__ is not None
    usage = str(getattr(__plugin_meta__, "usage", "") or "")
    assert usage, "komari_roulette 必须通过 PluginMetadata.usage 提供帮助"
    for marker in ROULETTE_USAGE_MARKERS:
        assert marker in usage, f"usage 缺少已确认文案片段: {marker!r}"
