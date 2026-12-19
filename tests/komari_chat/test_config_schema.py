"""KomariChat 动态配置跨字段预算约束测试。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from komari_bot.plugins.komari_chat.config_schema import KomariChatConfigSchema


@pytest.mark.parametrize(
    "overrides",
    [
        # total == per_round（下界相等边界合法）
        {"agent_max_tool_calls_per_round": 4, "agent_max_total_tool_calls": 4},
        # total == rounds * per_round（上界相等边界合法）
        {
            "agent_max_rounds": 2,
            "agent_max_tool_calls_per_round": 4,
            "agent_max_total_tool_calls": 8,
        },
        # 下界合法组合：total == per_round == 2，rounds=2 -> 2 <= 2 <= 4
        {
            "agent_max_rounds": 2,
            "agent_max_tool_calls_per_round": 2,
            "agent_max_total_tool_calls": 2,
        },
        # 上界合法组合：total == 20*8 == 64
        {
            "agent_max_rounds": 20,
            "agent_max_tool_calls_per_round": 8,
            "agent_max_total_tool_calls": 64,
        },
    ],
)
def test_agent_budget_cross_field_boundary_combinations_accepted(
    overrides: dict[str, int],
) -> None:
    """AC2：单轮预算 <= 总预算 <= 轮次 x 单轮预算的相等边界组合可接受。"""
    assert KomariChatConfigSchema(**overrides) is not None


@pytest.mark.parametrize(
    "overrides",
    [
        # 单轮预算 > 总预算
        {"agent_max_tool_calls_per_round": 5, "agent_max_total_tool_calls": 4},
        # 总预算 > 轮次 x 单轮预算
        {
            "agent_max_rounds": 2,
            "agent_max_tool_calls_per_round": 4,
            "agent_max_total_tool_calls": 9,
        },
        # 同时越界与跨字段非法：total 161 > 20*8
        {
            "agent_max_rounds": 20,
            "agent_max_tool_calls_per_round": 8,
            "agent_max_total_tool_calls": 161,
        },
        # 单字段下界 + 跨字段：total=1 低于 2
        {
            "agent_max_rounds": 2,
            "agent_max_tool_calls_per_round": 1,
            "agent_max_total_tool_calls": 1,
        },
    ],
)
def test_agent_budget_cross_field_invalid_combinations_rejected(
    overrides: dict[str, int],
) -> None:
    """AC2：Pydantic 拒绝跨字段非法组合。"""
    with pytest.raises(ValidationError):
        KomariChatConfigSchema(**overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        # 相等边界合法：total == max_bytes
        {
            "vision_image_download_max_bytes": 2 * 1024 * 1024,
            "vision_image_download_total_max_bytes": 2 * 1024 * 1024,
        },
        # 相等边界合法：total_timeout == connect_timeout
        {
            "vision_image_download_connect_timeout_seconds": 10.0,
            "vision_image_download_total_timeout_seconds": 10.0,
        },
    ],
)
def test_image_budget_cross_field_boundary_combinations_accepted(
    overrides: dict[str, object],
) -> None:
    """AC2：跨字段相等边界组合可接受。"""
    assert KomariChatConfigSchema(**overrides) is not None


@pytest.mark.parametrize(
    "overrides",
    [
        # 总字节上限 < 单图字节上限
        {
            "vision_image_download_max_bytes": 2 * 1024 * 1024,
            "vision_image_download_total_max_bytes": 1024 * 1024,
        },
        # 总时限 < 连接超时
        {
            "vision_image_download_connect_timeout_seconds": 10.0,
            "vision_image_download_total_timeout_seconds": 5.0,
        },
    ],
)
def test_image_budget_cross_field_invalid_combinations_rejected(
    overrides: dict[str, object],
) -> None:
    """AC2：Pydantic 拒绝跨字段非法组合。"""
    with pytest.raises(ValidationError):
        KomariChatConfigSchema(**overrides)
