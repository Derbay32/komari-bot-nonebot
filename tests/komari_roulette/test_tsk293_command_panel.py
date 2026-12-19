"""Validate the static menu artifact against supported command entry points.

These checks do not emulate the QQ client or prove its slash/@ insertion.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from komari_bot.plugins.komari_roulette.qq.parser import parse_command

_MANIFEST = Path(__file__).resolve().parents[2] / "resources/qq/command-panel.json"
_ROULETTE_COMMANDS = [
    ("轮盘 开局", "create"),
    ("轮盘 加入", "join"),
    ("轮盘 退出", "leave"),
    ("轮盘 取消", "cancel"),
    ("轮盘 开始", "start"),
    ("轮盘 开枪", "shoot"),
    ("轮盘 弃权", "forfeit"),
    ("轮盘 结束", "end_turn"),
    ("轮盘 装填", "reload"),
    ("轮盘 道具", "open_item_panel"),
    ("轮盘 排行榜", "leaderboard"),
]


def _items() -> list[dict[str, object]]:
    return json.loads(_MANIFEST.read_text(encoding="utf-8"))["items"]


@pytest.mark.parametrize(("name", "intent"), _ROULETTE_COMMANDS)
def test_menu_text_maps_to_the_real_roulette_parser(name: str, intent: str) -> None:
    assert name in [item["name"] for item in _items()]
    command = parse_command(f"/{name}")
    assert command is not None
    assert command.intent == intent
