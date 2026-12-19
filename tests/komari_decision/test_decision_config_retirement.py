"""判定配置保留字段的写入边界验收。

TSK-190 / ADR-0018 退役历史场景与总结字段后，这里只保留当前
``komari_decision`` 强类型配置的真实行为：Jev 字段校验器仍在配置构造时
生效，``bot_aliases`` 仍接受逗号分隔字符串。
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from pydantic import ValidationError

from komari_bot.config.typed_config import ensure_typed_config_model


def _decision_schema() -> type[Any]:
    schema = ensure_typed_config_model("komari_decision")
    assert schema is not None
    return cast("type[Any]", schema)


def test_retained_fields_keep_their_validators() -> None:
    """Jev 校验器在配置写入边界保持原有严格性。"""
    for rejected in (
        {"jev_base_url": "ftp://example.invalid"},
        {"jev_base_url": "https://user:pw@example.invalid"},
        {"jev_api_key": "has space"},
        {"jev_model": "   "},
        {"jev_http_timeout_seconds": 0},
        {"jev_request_timeout_seconds": float("inf")},
        {"queue_timeout_seconds": 0},
        {"reference_timeout_seconds": -1.0},
    ):
        with pytest.raises(ValidationError):
            _decision_schema()(**rejected)


def test_bot_aliases_accepts_comma_separated_string() -> None:
    """别名仍是可运维的输入事实：逗号分隔字符串解析为列表。"""
    assert _decision_schema()(bot_aliases="小鞠,komari").bot_aliases == [
        "小鞠",
        "komari",
    ]
